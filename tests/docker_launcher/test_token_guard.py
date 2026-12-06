"""RED tests for REQ-AGY-003: agy_docker.token_guard."""

from __future__ import annotations

import fcntl
import importlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

LAUNCHER_DIR = (
    Path(__file__).resolve().parents[2] / "bridges/agy-bridge/docker_launcher"
)
DEFAULT_TOKEN = {"synthetic": "SLOT-SECRET", "refresh_token": "SYNTH-REFRESH-1"}


def _load_token_guard():
    if str(LAUNCHER_DIR) not in sys.path:
        sys.path.insert(0, str(LAUNCHER_DIR))
    return importlib.import_module("agy_docker.token_guard")


def _make_slot(
    tmp_path: Path, payload: bytes | None = None, name: str = "slot1"
) -> tuple[Path, Path, Path]:
    slot_home = tmp_path.resolve() / name
    gem_dir = slot_home / ".gemini"
    cli_dir = gem_dir / "antigravity-cli"
    cli_dir.mkdir(parents=True, mode=0o700)
    for d in (slot_home, gem_dir, cli_dir):
        os.chmod(d, 0o700)
    canonical = gem_dir / "jetski-standalone-oauth-token"
    raw = json.dumps(DEFAULT_TOKEN).encode("utf-8") if payload is None else payload
    canonical.write_bytes(raw)
    os.chmod(canonical, 0o600)
    alias = cli_dir / "antigravity-oauth-token"
    alias.symlink_to("../jetski-standalone-oauth-token")
    return slot_home, canonical, alias


def _make_snap_root(tmp_path: Path) -> Path:
    snap_root = tmp_path.resolve() / "snapshots"
    snap_root.mkdir(mode=0o700)
    os.chmod(snap_root, 0o700)
    return snap_root


def _inject_unsafe_artifact(slot_home: Path, tmp_path: Path, kind: str) -> None:
    gem_dir = slot_home / ".gemini"
    cli_dir = gem_dir / "antigravity-cli"
    target = tmp_path.resolve() / "outside.txt"
    target.write_text("dummy", encoding="utf-8")
    if kind == "stray_oauth":
        (gem_dir / "oauth_copy.json").write_text("{}", encoding="utf-8")
    elif kind == "gem_cache_link":
        (gem_dir / "cache").symlink_to(target)
    elif kind == "cli_cache_link":
        (cli_dir / "cache").symlink_to(target)
    elif kind == "nested_link":
        sub = cli_dir / "nested"
        sub.mkdir(mode=0o700)
        (sub / "cache").symlink_to(target)
    elif kind == "dangling_link":
        (cli_dir / "dangling").symlink_to(tmp_path.resolve() / "missing")
    elif kind == "dir_link":
        ext_dir = tmp_path.resolve() / "ext_dir"
        ext_dir.mkdir(mode=0o700)
        (cli_dir / "dirlink").symlink_to(ext_dir)


def test_valid_snapshot_permissions_isolation_and_cleanup(tmp_path: Path) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path)
    snap = tg.create_snapshot(slot_home, _make_snap_root(tmp_path))
    assert stat.S_IMODE(snap.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(snap.path.parent.stat().st_mode) == 0o700
    assert snap.path.read_bytes() == canonical.read_bytes()
    orig_ino, orig_bytes = canonical.stat().st_ino, canonical.read_bytes()
    snap.path.write_bytes(b'{"synthetic": "MUTATED"}')
    assert canonical.read_bytes() == orig_bytes
    assert canonical.stat().st_ino == orig_ino
    snap.cleanup()
    assert not snap.path.exists() and not snap.path.parent.exists()
    snap.cleanup()


@pytest.mark.parametrize(
    ("bad_bytes", "secret"),
    [
        (b'{"synthetic": "SECRET-BROKEN"', "SECRET-BROKEN"),
        (b'{"a":', None),
        (b"", None),
        (b'["SECRET-ARRAY"]', "SECRET-ARRAY"),
        (b"\xff\xfeSECRET-NONUTF8", "SECRET-NONUTF8"),
    ],
)
def test_corrupt_token_rejected_without_leaking_secret(
    tmp_path: Path, bad_bytes: bytes, secret: str | None
) -> None:
    tg = _load_token_guard()
    slot_home, _, _ = _make_slot(tmp_path, payload=bad_bytes)
    with pytest.raises(Exception) as exc_info:
        tg.create_snapshot(slot_home, _make_snap_root(tmp_path))
    msg = str(exc_info.value)
    assert "CORRUPT_SLOT_TOKEN" in msg
    if secret is not None:
        assert secret not in msg


def test_unsafe_symlink_on_token_and_parent(tmp_path: Path) -> None:
    tg, snap_root = _load_token_guard(), _make_snap_root(tmp_path)
    slot1, canonical1, _ = _make_slot(tmp_path, name="slot_tok_link")
    real_tok = tmp_path.resolve() / "real_tok"
    real_tok.write_bytes(canonical1.read_bytes())
    os.chmod(real_tok, 0o600)
    canonical1.unlink()
    canonical1.symlink_to(real_tok)
    with pytest.raises(Exception, match="SLOT_UNSAFE"):
        tg.create_snapshot(slot1, snap_root)
    slot2, _, _ = _make_slot(tmp_path, name="slot_parent_link")
    real_gem = tmp_path.resolve() / "real_gem"
    (slot2 / ".gemini").rename(real_gem)
    (slot2 / ".gemini").symlink_to(real_gem)
    with pytest.raises(Exception, match="SLOT_UNSAFE"):
        tg.create_snapshot(slot2, snap_root)


@pytest.mark.parametrize("case", ["hardlink", "mode_644", "parent_022", "foreign_uid"])
def test_unsafe_stat_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    tg = _load_token_guard()
    slot_home, canonical, _ = _make_slot(tmp_path, name=f"slot_{case}")
    if case == "hardlink":
        os.link(canonical, slot_home / "hardlink_copy")
    elif case == "mode_644":
        os.chmod(canonical, 0o644)
    elif case == "parent_022":
        os.chmod(slot_home / ".gemini", 0o720)
    elif case == "foreign_uid":
        orig_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: orig_uid + 1)
    with pytest.raises(Exception, match="SLOT_UNSAFE"):
        tg.create_snapshot(slot_home, _make_snap_root(tmp_path))


@pytest.mark.parametrize("alias_case", ["wrong_rel", "absolute", "missing"])
def test_unsafe_alias_and_env_allow_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias_case: str
) -> None:
    tg = _load_token_guard()
    slot_home, canonical, alias = _make_slot(tmp_path, name=f"slot_{alias_case}")
    monkeypatch.setenv("AGY_DOCKER_TOKEN_ALIAS_ALLOW", "*")
    alias.unlink()
    if alias_case == "wrong_rel":
        alias.symlink_to("../other-token")
    elif alias_case == "absolute":
        alias.symlink_to(str(canonical))
    with pytest.raises(Exception, match="SLOT_UNSAFE"):
        tg.create_snapshot(slot_home, _make_snap_root(tmp_path))


@pytest.mark.parametrize(
    "kind",
    [
        "stray_oauth",
        "gem_cache_link",
        "cli_cache_link",
        "nested_link",
        "dangling_link",
        "dir_link",
    ],
)
def test_unsafe_stray_files_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    tg = _load_token_guard()
    slot_home, _, _ = _make_slot(tmp_path, name=f"slot_{kind}")
    monkeypatch.setenv("AGY_DOCKER_TOKEN_ALIAS_ALLOW", "cache,oauth_copy.json,*")
    _inject_unsafe_artifact(slot_home, tmp_path, kind)
    with pytest.raises(Exception, match="SLOT_UNSAFE"):
        tg.create_snapshot(slot_home, _make_snap_root(tmp_path))


def test_sweep_stale_removes_only_unlocked_dead_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, snap_root = _load_token_guard(), _make_snap_root(tmp_path)
    stale_dir = snap_root / "snap-999991-dead"
    stale_dir.mkdir(mode=0o700)
    (stale_dir / ".lock").write_bytes(b"")

    def _dead_kill(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _dead_kill)
    tg.sweep_stale(snap_root)
    assert not stale_dir.exists()


@pytest.mark.parametrize("case", ["no_lock", "busy_lock", "live_pid", "perm_error"])
def test_sweep_stale_skips_protected_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    tg, snap_root = _load_token_guard(), _make_snap_root(tmp_path)
    snap_dir = snap_root / f"snap-999992-{case}"
    snap_dir.mkdir(mode=0o700)
    lock_fd = None
    if case != "no_lock":
        (snap_dir / ".lock").write_bytes(b"")
    if case == "busy_lock":
        lock_fd = os.open(snap_dir / ".lock", os.O_RDWR)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

    def _fake_kill(_pid: int, _sig: int) -> None:
        if case == "live_pid":
            return None
        if case == "perm_error":
            raise PermissionError
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", _fake_kill)
    try:
        tg.sweep_stale(snap_root)
        assert snap_dir.exists()
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def test_snapshot_rw_refresh_rotation_stderr_and_no_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tg = _load_token_guard()
    slot_home, _, _ = _make_slot(tmp_path)
    monkeypatch.setenv("AGY_DOCKER_TOKEN_SNAPSHOT_RW", "1")
    snap = tg.create_snapshot(slot_home, _make_snap_root(tmp_path))
    rotated = {"synthetic": "SLOT-SECRET", "refresh_token": "SYNTH-REFRESH-2"}
    snap.path.write_text(json.dumps(rotated), encoding="utf-8")
    snap.cleanup()
    err = capsys.readouterr().err
    assert "SNAPSHOT_REFRESH_ROTATED" in err
    for secret in ("SYNTH-REFRESH-1", "SYNTH-REFRESH-2", "SLOT-SECRET"):
        assert secret not in err


def test_snapshot_rw_no_marker_when_refresh_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tg = _load_token_guard()
    slot_home, _, _ = _make_slot(tmp_path)
    monkeypatch.setenv("AGY_DOCKER_TOKEN_SNAPSHOT_RW", "1")
    snap = tg.create_snapshot(slot_home, _make_snap_root(tmp_path))
    snap.cleanup()
    assert "SNAPSHOT_REFRESH_ROTATED" not in capsys.readouterr().err


def test_check_slot_does_not_create_snapshot_or_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tg, snap_root = _load_token_guard(), _make_snap_root(tmp_path)
    slot_home, _, _ = _make_slot(tmp_path, name="slot_check")

    def _forbid_popen(*_args, **_kwargs):
        raise AssertionError("Popen must not be called by check_slot")

    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)
    cfg = SimpleNamespace(
        slots_dir=tmp_path.resolve(),
        snapshot_root=snap_root,
        slot_homes={"slot_check": slot_home},
    )
    tg.check_slot(cfg, "slot_check")
    assert list(snap_root.iterdir()) == []
    alias = slot_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    (target := alias.readlink(), alias.unlink(), alias.write_text(""), alias.chmod(0o600))
    for bad in (slot_home.name, ".", "..", "a/b"):
        with pytest.raises(ValueError, match="SLOT_UNSAFE"):
            tg.check_slot(__import__("types").SimpleNamespace(slots_dir=slot_home.parent), bad)
    (alias.unlink(), alias.symlink_to(target))
    d = snap_root / "snap-999999-w"
    (d.mkdir(0o700), (d / ".lock").write_text(""), (d / ".lock").chmod(0o622))
    tg.sweep_stale(snap_root)
    assert d.exists()
    ((d / ".lock").unlink(), d.rmdir())
    closed, os = [], __import__("os")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "close", lambda fd, close=os.close: (closed.append(fd), close(fd))[1])
        patch.setattr(__import__("pathlib").Path, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
        with pytest.raises(OSError, match="disk"):
            tg.create_snapshot(slot_home, snap_root)
    assert closed and list(snap_root.iterdir()) == []
