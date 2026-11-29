"""Security tests for OPEN-04 / B-12: salted HMAC owner hash, fail-closed checks, X-Turn-Id isolation, redaction."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from core.turn_owner_policy import (
    OWNER_SALT_ENV,
    compute_owner_hash,
    generate_server_turn_id,
    get_owner_salt_info,
    hash_owner_token,
    owner_mismatch,
    qualify_turn_id,
    redact_turn_snapshot,
    validate_turn_id,
)
from core.turn_session_manager import (
    InvalidTurnIdError,
    TurnForbiddenError,
    TurnSessionManager,
)


def _create_turn(
    manager: TurnSessionManager,
    *,
    owner: str,
    requested_turn_id: str | None = None,
    prompt: str = "hello",
    scoped: bool = False,
) -> Any:
    turn, _ = manager.create_or_attach_turn(
        model="claude-4.6-opus",
        backend="droid",
        cwd="/tmp",
        messages=[{"role": "user", "content": prompt}],
        session_id="sess-sec",
        owner_token_hash=owner,
        requested_turn_id=requested_turn_id,
        stream=True,
        scope_client_turn_id=scoped,
    )
    return turn


def test_salted_hmac_owner_hash_env_and_csprng_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(OWNER_SALT_ENV, raising=False)
    fallback_info = get_owner_salt_info()
    assert fallback_info.source == "process_csprng"
    assert fallback_info.is_ephemeral is True
    assert fallback_info.salt_len == 32
    assert len(fallback_info.salt_fingerprint) == 12
    assert fallback_info.salt.hex() not in repr(fallback_info)

    unsalted = hashlib.sha256(b"secret-token").hexdigest()
    h1 = hash_owner_token("secret-token")
    h2 = hash_owner_token("secret-token")
    assert h1 == h2 and len(h1) == 64 and h1 != unsalted

    monkeypatch.setenv(OWNER_SALT_ENV, "configured-server-salt-v1")
    env_info = get_owner_salt_info()
    assert env_info.source == "env" and env_info.is_ephemeral is False
    h_env = hash_owner_token("secret-token")
    assert h_env == compute_owner_hash("secret-token", b"configured-server-salt-v1")
    assert h_env != h1 and h_env != unsalted

    with pytest.raises(ValueError, match="non-empty"):
        compute_owner_hash("tok", b"")
    assert (
        hash_owner_token("") == ""
        and hash_owner_token("   ") == ""
        and hash_owner_token(None) == ""
    )


@pytest.mark.parametrize(
    ("stored", "caller", "expected"),
    [
        ("", "", True),
        (None, None, True),
        ("", "owner-a", True),
        ("owner-a", "", True),
        ("owner-a", None, True),
        (None, "owner-a", True),
        ("   ", "   ", True),
        ("owner-a", "owner-b", True),
        ("owner-a", "owner-a", False),
    ],
)
def test_owner_mismatch_is_strictly_fail_closed(
    stored: str | None,
    caller: str | None,
    expected: bool,
) -> None:
    assert owner_mismatch(stored, caller) is expected


def test_empty_owner_stored_or_caller_always_returns_403(tmp_path: Path) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    owner_a = hash_owner_token("tok-a")
    owned_turn = _create_turn(manager, owner=owner_a, requested_turn_id="t-owned")
    unowned_turn = _create_turn(manager, owner="", prompt="unowned")

    for empty_caller in ("", "   ", None):
        with pytest.raises(TurnForbiddenError):
            manager.get_turn(owned_turn.turn_id, owner_token_hash=empty_caller)
        with pytest.raises(TurnForbiddenError):
            manager.get_turn_snapshot(owned_turn.turn_id, owner_token_hash=empty_caller)
        with pytest.raises(TurnForbiddenError):
            manager.cancel_turn(owned_turn.turn_id, owner_token_hash=empty_caller)

    for caller in (owner_a, "", None):
        with pytest.raises(TurnForbiddenError):
            manager.get_turn(unowned_turn.turn_id, owner_token_hash=caller)
        with pytest.raises(TurnForbiddenError):
            manager.get_turn_snapshot(unowned_turn.turn_id, owner_token_hash=caller)
        with pytest.raises(TurnForbiddenError):
            manager.cancel_turn(unowned_turn.turn_id, owner_token_hash=caller)
    assert (
        manager.find_active_by_key(unowned_turn.turn_key, owner_token_hash="") is None
    )


def test_disk_snapshot_missing_owner_hash_fails_closed_403(tmp_path: Path) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    manager.ensure_state_dirs()
    legacy_path = manager.turns_dir / "legacy-no-owner.json"
    legacy_path.write_text(
        json.dumps({"turn_id": "legacy-no-owner", "status": "completed"}),
        encoding="utf-8",
    )

    with pytest.raises(TurnForbiddenError):
        manager.get_turn_snapshot(
            "legacy-no-owner", owner_token_hash=hash_owner_token("tok-a")
        )
    with pytest.raises(TurnForbiddenError):
        manager.get_turn_snapshot("legacy-no-owner", owner_token_hash="")


def test_client_turn_id_namespace_isolates_two_clients(tmp_path: Path) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    owner_a = hash_owner_token("client-alpha")
    owner_b = hash_owner_token("client-beta")
    turn_a = _create_turn(
        manager, owner=owner_a, requested_turn_id="shared-id", prompt="a", scoped=True
    )
    turn_b = _create_turn(
        manager, owner=owner_b, requested_turn_id="shared-id", prompt="b", scoped=True
    )
    assert turn_a.turn_id.startswith("client:") and turn_b.turn_id.startswith("client:")
    assert turn_a.turn_id != turn_b.turn_id
    assert validate_turn_id(turn_a.turn_id) and validate_turn_id(turn_b.turn_id)

    srv_id = generate_server_turn_id()
    assert srv_id.startswith("srv:") and validate_turn_id(srv_id)
    assert qualify_turn_id(None, owner_a).startswith("srv:")

    with pytest.raises(TurnForbiddenError):
        manager.get_turn(turn_a.turn_id, owner_token_hash=owner_b)
    with pytest.raises(TurnForbiddenError):
        manager.cancel_turn(turn_a.turn_id, owner_token_hash=owner_b)
    with pytest.raises(TurnForbiddenError):
        _create_turn(
            manager, owner=owner_b, requested_turn_id=turn_a.turn_id, scoped=True
        )
    for bad_id in ("srv:forged1234", "../escape"):
        with pytest.raises(InvalidTurnIdError):
            _create_turn(manager, owner=owner_a, requested_turn_id=bad_id, scoped=True)
    long_id = qualify_turn_id("a" * 64, owner_a)
    assert len(long_id) <= 64 and validate_turn_id(long_id)


def _http_create_turn(
    manager: TurnSessionManager, owner_hash: str, x_turn_id: str, prompt: str
) -> Any:
    from types import SimpleNamespace
    from core.http_post_dispatch import _create_turn as http_create

    host = SimpleNamespace(
        TURN_MANAGER=manager, _owner_token_hash=lambda _h: owner_hash
    )
    handler = SimpleNamespace(
        _effective_idle_timeout_s=lambda: 30.0,
        _effective_safety_cap_s=lambda: 120.0,
    )
    route = SimpleNamespace(
        host=host,
        handler=handler,
        model_id="m",
        model={"backend": "droid"},
        request={"stream": True},
    )
    ctx = {
        "cwd": "/tmp",
        "messages": [{"role": "user", "content": prompt}],
        "raw_key": "",
        "keyed": False,
        "requested_turn_id": x_turn_id,
        "resume_turn_id": "",
        "emulate_tools": False,
    }
    return http_create(route, ctx)[0]  # type: ignore[arg-type]


def test_http_ingress_scopes_x_turn_id_and_internal_preserves_raw_fail_closed(
    tmp_path: Path,
) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    owner_a = hash_owner_token("http-alpha")
    owner_b = hash_owner_token("http-beta")
    ta = _http_create_turn(manager, owner_a, "same-http-id", "a")
    tb = _http_create_turn(manager, owner_b, "same-http-id", "b")
    assert ta.turn_id.startswith("client:") and tb.turn_id.startswith("client:")
    assert ta.turn_id != tb.turn_id

    internal = _create_turn(
        manager, owner="owner-1", requested_turn_id="turn-internal-01"
    )
    assert internal.turn_id == "turn-internal-01"
    with pytest.raises(TurnForbiddenError):
        _create_turn(manager, owner="owner-2", requested_turn_id="turn-internal-01")
    with pytest.raises(TurnForbiddenError):
        _create_turn(manager, owner=owner_b, requested_turn_id=ta.turn_id)
    with pytest.raises(InvalidTurnIdError):
        _create_turn(manager, owner="owner-1", requested_turn_id="srv:forged")


def test_owner_hash_redacted_from_get_and_externalized_snapshots(
    tmp_path: Path,
) -> None:
    manager = TurnSessionManager(state_root=tmp_path)
    owner_a = hash_owner_token("client-alpha")
    turn = _create_turn(manager, owner=owner_a, requested_turn_id="redact-me")
    turn.buffer.append("content", "safe response")

    direct_snap = turn.to_snapshot_dict()
    mem_snap = manager.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_a)
    assert "owner_token_hash" not in direct_snap and "owner_hash" not in direct_snap
    assert "owner_token_hash" not in mem_snap and "owner_hash" not in mem_snap
    assert owner_a not in json.dumps(mem_snap)

    # Persist to disk, evict from RAM, verify disk read still authenticates AND redacts
    manager.persist_turn_snapshot(turn)
    manager._turns_by_id.clear()  # noqa: SLF001
    with pytest.raises(TurnForbiddenError):
        manager.get_turn_snapshot(
            turn.turn_id, owner_token_hash=hash_owner_token("intruder")
        )
    disk_snap = manager.get_turn_snapshot(turn.turn_id, owner_token_hash=owner_a)
    assert "owner_token_hash" not in disk_snap and "owner_hash" not in disk_snap
    assert owner_a not in json.dumps(disk_snap)

    # Pure helper strips nested owner keys without mutating source
    src: dict[str, Any] = {
        "turn_id": "t1",
        "owner_token_hash": "h1",
        "meta": {"owner_hash": "h2", "ok": True},
    }
    redacted = redact_turn_snapshot(src)
    assert "owner_token_hash" not in redacted and "owner_hash" not in redacted["meta"]
    assert src["owner_token_hash"] == "h1"
