"""Runtime artifact and snapshot sanitization tests for agy_docker.token_guard."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.docker_launcher.test_token_guard import (
    _load_token_guard,
    _make_slot,
    _make_snap_root,
)


@pytest.mark.parametrize("mode", [0o644, 0o600])
@pytest.mark.parametrize("tamper", [None, "symlink", "backup"])
def test_check_slot_runtime_artifacts(tmp_path: Path, tamper: str | None, mode: int) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path)
    gem = canonical.parent
    cli = gem / "antigravity-cli"
    for directory in (gem / "config", cli / "log", cli / "cache"):
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    log = cli / "log" / "cli-1.log"
    log.write_bytes(b"runtime log")
    log.chmod(mode)
    link = cli / "cli.log"
    link.symlink_to("log/cli-1.log")
    backup = canonical.with_name(canonical.name + ".bak")
    backup.write_bytes(canonical.read_bytes())
    backup.chmod(0o600)
    lock = gem / ".keepalive.lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    cfg = SimpleNamespace(slots_dir=slot_home.parent, slot_homes={slot_home.name: slot_home})
    assert tg.check_slot(cfg, slot_home.name) is None
    if tamper == "symlink":
        (gem / "secret").write_bytes(b"secret")
        link.unlink()
        link.symlink_to("../secret")
    elif tamper == "backup":
        backup.chmod(0o602)
    if tamper is not None:
        with pytest.raises(ValueError, match="^SLOT_UNSAFE$"):
            tg.check_slot(cfg, slot_home.name)


@pytest.mark.parametrize("tamper", ["two-hop", "log/../x", "log/sub/x", "log/", "symlink-dir"])
def test_check_slot_rejects_unsafe_cli_log(tmp_path: Path, tamper: str) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path)
    cli = canonical.parent / "antigravity-cli"
    log_dir = cli / "log"
    log_dir.mkdir(mode=0o755)
    log_dir.chmod(0o755)
    leaf = log_dir / "cli-1.log"
    if tamper == "two-hop":
        leaf.symlink_to("../../jetski-standalone-oauth-token")
    else:
        leaf.write_bytes(b"runtime log")
        leaf.chmod(0o600)
    if tamper == "symlink-dir":
        log_dir.rename(cli / "real-log")
        log_dir.symlink_to("real-log", target_is_directory=True)
    target = tamper if tamper.startswith("log/") else "log/cli-1.log"
    (cli / "cli.log").symlink_to(target)
    cfg = SimpleNamespace(slots_dir=slot_home.parent, slot_homes={slot_home.name: slot_home})
    with pytest.raises(ValueError, match="^SLOT_UNSAFE$"):
        tg.check_slot(cfg, slot_home.name)


@pytest.mark.parametrize("operation", ["check_slot", "create_snapshot"])
@pytest.mark.parametrize(
    ("relative_path", "target"),
    [
        ("cache/antigravity-oauth-token", "../../jetski-standalone-oauth-token.bak"),
        ("cache/my-token.json", None),
        ("brain/sub/evil", "../../../secret"),
        ("cli.log", "log/missing.log"),
    ],
)
def test_runtime_artifacts_rejected(
    tmp_path: Path, operation: str, relative_path: str, target: str | None
) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path)
    cli = canonical.parent / "antigravity-cli"
    artifact = cli / relative_path
    artifact.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if target is None:
        artifact.write_bytes(b"secret")
        artifact.chmod(0o600)
    else:
        if target != "log/missing.log":
            destination = artifact.parent / target
            destination.write_bytes(b"secret")
            destination.chmod(0o600)
        else:
            (cli / "log").mkdir(mode=0o755)
        artifact.symlink_to(target)
    cfg = SimpleNamespace(slots_dir=slot_home.parent, slot_homes={slot_home.name: slot_home})
    snap_root = _make_snap_root(tmp_path)
    with pytest.raises(ValueError, match="^SLOT_UNSAFE$"):
        if operation == "check_slot":
            tg.check_slot(cfg, slot_home.name)
        else:
            tg.create_snapshot(slot_home, snap_root, sanitize_fn=bytes)


def test_snapshot_writes_sanitized_bytes(tmp_path: Path) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path)
    original, sanitized = canonical.read_bytes(), b'{"synthetic":"SLOT-SECRET"}\n'

    def sanitize_token_bytes(raw: bytes) -> bytes:
        assert raw == original
        return sanitized

    snap = tg.create_snapshot(slot_home, _make_snap_root(tmp_path), sanitize_fn=sanitize_token_bytes)
    try:
        assert snap.path.read_bytes() == sanitized
        assert "refresh_token" not in json.loads(snap.path.read_bytes())
        assert canonical.read_bytes() == original
    finally:
        snap.cleanup()
