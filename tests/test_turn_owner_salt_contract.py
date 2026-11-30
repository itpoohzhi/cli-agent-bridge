"""Tests for F-025: durable turn owner salt contract, one-time ephemeral warning, and restart-mismatch diagnostic."""

from __future__ import annotations

import json
import logging
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from core.turn_owner_policy import (
    OWNER_SALT_ENV,
    diagnose_snapshot_salt_mismatch,
    get_owner_salt_info,
    hash_owner_token,
    redact_turn_snapshot,
    reset_process_owner_salt_state,
)
from core.turn_session_manager import TurnForbiddenError, TurnSessionManager


@pytest.fixture(autouse=True)
def _clean_owner_salt_state() -> Iterator[None]:
    """Guarantee zero process-salt state leaks across forward/reverse test order (T-ISO-I2)."""
    reset_process_owner_salt_state()
    try:
        yield
    finally:
        reset_process_owner_salt_state()


def _create_turn(
    manager: TurnSessionManager,
    *,
    owner: str,
    requested_turn_id: str | None = None,
    prompt: str = "salt-contract-probe",
) -> Any:
    turn, _ = manager.create_or_attach_turn(
        model="claude-4.6-opus",
        backend="droid",
        cwd="/tmp",
        messages=[{"role": "user", "content": prompt}],
        session_id="sess-salt",
        owner_token_hash=owner,
        requested_turn_id=requested_turn_id,
        stream=True,
    )
    return turn


def test_ephemeral_salt_warns_once_with_fingerprint_and_never_logs_raw_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(OWNER_SALT_ENV, raising=False)
    caplog.set_level(logging.WARNING, logger="core.turn_owner_policy")

    info1 = get_owner_salt_info()
    info2 = get_owner_salt_info()

    assert info1.is_ephemeral is True and info1.source == "process_csprng"
    assert info2.salt_fingerprint == info1.salt_fingerprint

    ephemeral_logs = [
        rec for rec in caplog.records if "turn_owner_salt_ephemeral" in rec.getMessage()
    ]
    assert len(ephemeral_logs) == 1
    msg = ephemeral_logs[0].getMessage()
    assert info1.salt_fingerprint in msg
    assert OWNER_SALT_ENV in msg
    assert info1.salt.hex() not in msg
    assert repr(info1.salt) not in msg
    assert info1.salt.hex() not in caplog.text

    # Reset hook simulates a fresh process and re-arms the one-time warning with a new fingerprint.
    caplog.clear()
    reset_process_owner_salt_state()
    info3 = get_owner_salt_info()
    assert info3.salt_fingerprint != info1.salt_fingerprint
    rearmed_logs = [
        rec for rec in caplog.records if "turn_owner_salt_ephemeral" in rec.getMessage()
    ]
    assert len(rearmed_logs) == 1
    assert info3.salt_fingerprint in rearmed_logs[0].getMessage()
    assert info3.salt.hex() not in caplog.text


def test_disk_snapshot_persists_owner_salt_fingerprint_and_public_reads_redact_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OWNER_SALT_ENV, "durable-secret-salt-alpha-0123456789")
    salt_info = get_owner_salt_info()
    manager = TurnSessionManager(state_root=tmp_path)
    owner_hash = hash_owner_token("client-token-alpha")
    turn = _create_turn(manager, owner=owner_hash, requested_turn_id="snap-fp-1")
    turn.buffer.append("content", "verified payload")

    disk_path = manager.persist_turn_snapshot(turn)
    assert disk_path is not None and disk_path.is_file()
    mode = stat.S_IMODE(disk_path.stat().st_mode)
    assert mode == 0o600

    raw_disk = json.loads(disk_path.read_text(encoding="utf-8"))
    assert raw_disk["owner_token_hash"] == owner_hash
    assert raw_disk["owner_salt_fingerprint"] == salt_info.salt_fingerprint
    assert "durable-secret-salt-alpha-0123456789" not in json.dumps(raw_disk)

    # Public/external responses MUST redact both owner_token_hash and owner_salt_fingerprint.
    direct_snap = turn.to_snapshot_dict()
    mem_snap = manager.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_hash)
    manager._turns_by_id.clear()  # noqa: SLF001
    disk_snap = manager.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_hash)

    for public_snap in (direct_snap, mem_snap, disk_snap):
        serialized = json.dumps(public_snap)
        assert "owner_token_hash" not in public_snap
        assert "owner_hash" not in public_snap
        assert "owner_salt_fingerprint" not in public_snap
        assert owner_hash not in serialized
        assert salt_info.salt_fingerprint not in serialized

    # Nested redaction in pure helper also strips owner_salt_fingerprint without mutating input.
    nested: dict[str, Any] = {
        "turn_id": "t1",
        "owner_token_hash": "h1",
        "owner_salt_fingerprint": salt_info.salt_fingerprint,
        "nested": {"owner_salt_fingerprint": "deadbeef1234", "safe": 1},
    }
    redacted = redact_turn_snapshot(nested)
    assert "owner_salt_fingerprint" not in redacted
    assert "owner_salt_fingerprint" not in redacted["nested"]
    assert redacted["nested"]["safe"] == 1
    assert nested["owner_salt_fingerprint"] == salt_info.salt_fingerprint


def test_simulated_restart_with_rotated_salt_fails_closed_403_and_logs_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_v1 = "secret-salt-before-restart-v1-999"
    secret_v2 = "secret-salt-after-restart-v2-888"
    monkeypatch.setenv(OWNER_SALT_ENV, secret_v1)
    fp_v1 = get_owner_salt_info().salt_fingerprint
    owner_v1 = hash_owner_token("owner-token-restart")

    manager_before = TurnSessionManager(state_root=tmp_path)
    turn = _create_turn(manager_before, owner=owner_v1, requested_turn_id="restart-1")
    turn.buffer.append("content", "persisted output")
    assert manager_before.persist_turn_snapshot(turn) is not None

    monkeypatch.setenv(OWNER_SALT_ENV, secret_v2)
    fp_v2 = get_owner_salt_info().salt_fingerprint
    assert fp_v2 != fp_v1
    owner_v2 = hash_owner_token("owner-token-restart")

    callback_logs: list[str] = []
    manager_after = TurnSessionManager(state_root=tmp_path, log_fn=callback_logs.append)
    caplog.set_level(logging.WARNING, logger="core.turn_owner_policy")
    caplog.clear()

    with pytest.raises(TurnForbiddenError):
        manager_after.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_v2)

    mismatch_logs = [
        rec for rec in caplog.records if "turn_owner_salt_mismatch" in rec.getMessage()
    ]
    assert len(mismatch_logs) == 1
    msg = mismatch_logs[0].getMessage()
    assert turn.turn_id in msg and fp_v1 in msg and fp_v2 in msg
    assert secret_v1 not in msg and secret_v2 not in msg
    assert owner_v1 not in msg and owner_v2 not in msg
    assert any("turn_owner_salt_mismatch" in entry for entry in callback_logs)


def test_same_salt_wrong_owner_403_does_not_emit_salt_mismatch_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(OWNER_SALT_ENV, "stable-salt-same-owner-check-v1")
    fp_v1 = get_owner_salt_info().salt_fingerprint
    owner_v1 = hash_owner_token("legitimate-owner")
    manager = TurnSessionManager(state_root=tmp_path)
    turn = _create_turn(manager, owner=owner_v1, requested_turn_id="same-salt-1")
    assert manager.persist_turn_snapshot(turn) is not None
    manager._turns_by_id.clear()  # noqa: SLF001

    caplog.set_level(logging.WARNING, logger="core.turn_owner_policy")
    caplog.clear()
    with pytest.raises(TurnForbiddenError):
        manager.get_turn_snapshot(
            turn.turn_id, owner_token_hash=hash_owner_token("intruder-token")
        )
    assert not [
        rec for rec in caplog.records if "turn_owner_salt_mismatch" in rec.getMessage()
    ]
    assert (
        diagnose_snapshot_salt_mismatch(turn.turn_id, {"owner_salt_fingerprint": fp_v1})
        is False
    )


def test_durable_env_salt_across_simulated_restart_succeeds_without_ephemeral_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    durable_salt = "production-durable-owner-salt-v1-000111222333"
    monkeypatch.setenv(OWNER_SALT_ENV, durable_salt)
    caplog.set_level(logging.WARNING, logger="core.turn_owner_policy")

    owner_before = hash_owner_token("client-durable")
    manager_1 = TurnSessionManager(state_root=tmp_path)
    turn = _create_turn(manager_1, owner=owner_before, requested_turn_id="durable-1")
    turn.buffer.append("content", "survives restart")
    assert manager_1.persist_turn_snapshot(turn) is not None

    # Simulate full process restart: clear in-process ephemeral salt state & construct fresh manager.
    reset_process_owner_salt_state()
    owner_after = hash_owner_token("client-durable")
    assert owner_after == owner_before

    manager_2 = TurnSessionManager(state_root=tmp_path)
    snap = manager_2.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_after)
    assert snap["turn_id"] == turn.turn_id
    assert snap["content"] == "survives restart"
    assert "owner_token_hash" not in snap
    assert "owner_salt_fingerprint" not in snap
    assert durable_salt not in json.dumps(snap)

    # No ephemeral or salt-mismatch warnings should have been emitted.
    assert not [
        rec
        for rec in caplog.records
        if "turn_owner_salt_ephemeral" in rec.getMessage()
        or "turn_owner_salt_mismatch" in rec.getMessage()
    ]


def test_ephemeral_restart_without_env_salt_fails_closed_403_and_logs_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv(OWNER_SALT_ENV, raising=False)
    info_before = get_owner_salt_info()
    owner_before = hash_owner_token("ephemeral-client")
    manager_before = TurnSessionManager(state_root=tmp_path)
    turn = _create_turn(manager_before, owner=owner_before, requested_turn_id="eph-1")
    assert manager_before.persist_turn_snapshot(turn) is not None

    # Simulate process restart without BRIDGE_TURN_OWNER_SALT -> fresh CSPRNG salt.
    caplog.set_level(logging.WARNING, logger="core.turn_owner_policy")
    caplog.clear()
    reset_process_owner_salt_state()
    info_after = get_owner_salt_info()
    assert info_after.is_ephemeral is True
    assert info_after.salt_fingerprint != info_before.salt_fingerprint
    owner_after = hash_owner_token("ephemeral-client")

    manager_after = TurnSessionManager(state_root=tmp_path)
    with pytest.raises(TurnForbiddenError):
        manager_after.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_after)

    mismatch_logs = [
        rec for rec in caplog.records if "turn_owner_salt_mismatch" in rec.getMessage()
    ]
    assert len(mismatch_logs) == 1
    msg = mismatch_logs[0].getMessage()
    assert turn.turn_id in msg
    assert info_before.salt_fingerprint in msg
    assert info_after.salt_fingerprint in msg
    assert "is_ephemeral=True" in msg
    assert info_before.salt.hex() not in msg and info_after.salt.hex() not in msg


def test_absolute_salt_file_path_inside_git_repo_rejected(tmp_path: Path) -> None:
    """F-001/013/015: абсолютный путь внутри git-репозитория отклоняется, файл не создаётся."""
    from core.turn_salt_loader import OWNER_SALT_FILE_ENV, load_owner_salt

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / "secrets" / "owner.salt"
    with pytest.raises(ValueError, match="git repository"):
        load_owner_salt({OWNER_SALT_FILE_ENV: str(target)})
    assert not target.exists()
    outside = tmp_path / "outside" / "owner.salt"
    assert load_owner_salt({OWNER_SALT_FILE_ENV: str(outside)}).source == "file"


def test_relative_traversal_and_symlink_into_git_repo_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-014: относительный traversal (`../repo/.owner-salt`) и симлинк в git-репо отклоняются."""
    from core.turn_salt_loader import OWNER_SALT_FILE_ENV, load_owner_salt

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    runner = tmp_path / "runner"
    runner.mkdir()
    link = runner / "link"
    link.symlink_to(repo)
    monkeypatch.chdir(runner)

    with pytest.raises(ValueError, match="git repository"):
        load_owner_salt({OWNER_SALT_FILE_ENV: "../repo/.owner-salt"})
    assert not (repo / ".owner-salt").exists()

    with pytest.raises(ValueError, match="git repository"):
        load_owner_salt({OWNER_SALT_FILE_ENV: "link/.owner-salt"})
    assert not (repo / ".owner-salt").exists()
