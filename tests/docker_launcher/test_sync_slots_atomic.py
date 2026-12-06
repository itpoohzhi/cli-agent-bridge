# pyright: reportMissingImports=false
"""Exercise atomic slot publication through a bash sync harness."""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

LAUNCHER_DIR = Path(__file__).resolve().parents[2] / "bridges/agy-bridge/docker_launcher"
SLOT = "slot1"
ALIAS_TARGET = "../jetski-standalone-oauth-token"
HARNESS = r"""#!/usr/bin/env bash
set -euo pipefail
umask 077
: "${ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR:?}" "${LAB:?}" "${SRC:?}" "${SLOTS:?}"
PUB=(python3 -I "$LAB/agy_docker/slot_publish.py")
one() {
  local id="$1" d="$SLOTS/$1"
  mkdir -p "$d/.gemini/antigravity-cli"
  "${PUB[@]}" --kind token --src "$SRC/$id/token.json" --dst "$d/.gemini/jetski-standalone-oauth-token" || { echo "slot FAIL $id"; return 1; }
  if [ -f "$SRC/$id/settings.json" ]; then "${PUB[@]}" --kind settings --src "$SRC/$id/settings.json" --dst "$d/.gemini/antigravity-cli/settings.json" || { echo "settings FAIL $id"; return 1; }; fi
  [ -L "$d/.gemini/antigravity-cli/antigravity-oauth-token" ] || ln -s ../jetski-standalone-oauth-token "$d/.gemini/antigravity-cli/antigravity-oauth-token"
}
sync() { one slot1; }
sync
"""

def _private_dir(path: Path) -> Path:
    _ = path.mkdir(mode=0o700), path.chmod(0o700)
    assert not path.is_symlink()
    return path

@pytest.fixture
def token_guard():
    if str(LAUNCHER_DIR) not in sys.path:
        sys.path.insert(0, str(LAUNCHER_DIR))
    return importlib.import_module("agy_docker.token_guard")

@pytest.fixture
def scripts(tmp_path):
    _ = (harness := tmp_path / "sync-slots.sh").write_text(HARNESS, encoding="utf-8"), harness.chmod(0o700)
    if not (external := os.environ.get("AGY_SYNC_SLOTS_SH")):
        return [harness]
    path = Path(external).expanduser().resolve(strict=True)
    assert path.is_file()
    return [harness, path]

def _setup(root: Path, script: Path):
    state = _private_dir(_private_dir(root) / "state")
    slots, sources = _private_dir(state / "slots"), _private_dir(state / "src")
    source, home = _private_dir(sources / SLOT) / "token.json", _private_dir(slots / SLOT)
    cli = _private_dir((gemini := _private_dir(home / ".gemini")) / "antigravity-cli")
    env = {**os.environ, "ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR": str(state), "LAB": str(LAUNCHER_DIR), "SRC": str(sources), "SLOTS": str(slots), "HOME": str(root)}
    return SimpleNamespace(script=script, root=root, source=source, dst=gemini / "jetski-standalone-oauth-token", alias=cli / "antigravity-oauth-token", env=env, cfg=SimpleNamespace(slots_root=slots))

def _payload(index: int) -> dict:
    return {"refresh_token": f"SYNTH-REFRESH-{index}", "synthetic": str(index) * 1024}
def _write_source(case, index: int) -> None:
    _ = case.source.write_text(json.dumps(_payload(index)), encoding="utf-8"), case.source.chmod(0o600)
def _sync(case):
    return subprocess.run(["bash", str(case.script)], cwd=case.root, env=case.env, capture_output=True, text=True, timeout=30, check=False)
def _assert_success(result) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
def _sample(case, token_guard) -> None:
    assert json.loads(case.dst.read_bytes()) in (_payload(0), _payload(1))
    assert os.readlink(case.alias) == ALIAS_TARGET
    assert json.loads(case.alias.read_bytes()) in (_payload(0), _payload(1))
    token_guard.check_slot(case.cfg, SLOT)

def test_sync_and_reader_are_atomic(tmp_path, scripts, token_guard):
    for index, script in enumerate(scripts):
        _ = _write_source(case := _setup(tmp_path / f"concurrent-{index}", script), 0), _assert_success(_sync(case)), _sample(case, token_guard)
        def publish():
            for generation in range(16):
                _ = _write_source(case, generation % 2), _assert_success(_sync(case))
        samples = 0
        with ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(publish)
            while not writer.done():
                _sample(case, token_guard)
                samples += 1
            writer.result()
        assert samples > 0
        _sample(case, token_guard)

def test_invalid_source_preserves_destination(tmp_path, scripts, token_guard):
    for index, script in enumerate(scripts):
        _ = _write_source(case := _setup(tmp_path / f"invalid-{index}", script), 0), _assert_success(_sync(case))
        original = case.dst.read_bytes()
        for invalid in (b'{"refresh_token":', b"[]"):
            _ = case.source.write_bytes(invalid), (result := _sync(case))
            assert result.returncode != 0 and case.dst.read_bytes() == original and os.readlink(case.alias) == ALIAS_TARGET
            token_guard.check_slot(case.cfg, SLOT)

def test_prepare_guard_modes(monkeypatch, capsys):
    from docker_launcher.agy_docker import launch
    cfg, dec, check_slot = MagicMock(name_random_bytes=2), MagicMock(identity=MagicMock(slot="slot1"), slot_home=Path("/tmp/slot1")), MagicMock()
    _ = monkeypatch.setattr(launch.token_guard, "check_slot", check_slot), monkeypatch.setattr(launch.token_guard, "create_snapshot", lambda _s, _r, **_kw: "SNAP")
    assert launch._prepare_guard(cfg, dec, {"AGY_DOCKER_TOKEN_GUARD": ""}) == ("SNAP", 0)
    capsys.readouterr()
    assert launch._prepare_guard(cfg, dec, {"AGY_DOCKER_TOKEN_GUARD": "off"}) == (None, 0)
    assert "TOKEN_GUARD_DISABLED" in capsys.readouterr().err
    check_slot.assert_not_called()
    assert launch._prepare_guard(cfg, dec, {"AGY_DOCKER_TOKEN_GUARD": "check_only"}) == (None, 0)
    _ = check_slot.assert_called_once_with(cfg, dec.identity.slot), capsys.readouterr()
    assert launch._prepare_guard(cfg, dec, {"AGY_DOCKER_TOKEN_GUARD": "invalid"}) == (None, 78)
    assert "TOKEN_GUARD_MODE_INVALID" in capsys.readouterr().err
    check_slot.side_effect = ValueError("bad")
    assert launch._prepare_guard(cfg, dec, {"AGY_DOCKER_TOKEN_GUARD": "check_only"}) == (None, 78)
    dec.kind, _ = launch.DecisionKind.DOCKER, monkeypatch.setattr(launch, "load_docker_config", lambda _e: cfg)
    _ = monkeypatch.setattr(launch, "evaluate_policy", lambda _c, _w, _a, _e=None: dec), monkeypatch.setattr(launch, "_prepare_guard", lambda *_a, _results=iter(((None, 78), (None, 0))): next(_results))
    monkeypatch.setattr(launch, "_prepare_slot_gemini", lambda *_a: None)
    assert launch.run_launcher([], env={"AGY_DOCKER_TOKEN_GUARD": "off"}) == 78
    seen_opts = {}
    monkeypatch.setattr(launch, "build_docker_argv", lambda _c, _d, _n, _a, opts: seen_opts.setdefault("opts", opts) and ["ok"])
    for obj, name, value in ((launch, "_supervise", lambda *_a: 0), (launch.sys.stdin, "isatty", lambda: True), (launch.sys.stdout, "isatty", lambda: False)):
        monkeypatch.setattr(obj, name, value)
    assert launch.run_launcher([], env={}) == 0 and not seen_opts["opts"].is_tty and not seen_opts["opts"].home_writable

def test_run_launcher_snapshot_rw_uses_injected_env(monkeypatch):
    from docker_launcher.agy_docker import launch
    _ = monkeypatch.setenv("AGY_DOCKER_TOKEN_SNAPSHOT_RW", "1")
    seen, dec = [], MagicMock(kind=launch.DecisionKind.DOCKER, identity=MagicMock(slot="slot1"), slot_home=Path("/tmp/slot1"))
    for name, res in (("load_docker_config", MagicMock(name_random_bytes=2)), ("evaluate_policy", dec), ("build_docker_argv", ["docker"]), ("_supervise", 0)):
        monkeypatch.setattr(launch, name, MagicMock(return_value=res))
    monkeypatch.setattr(launch, "_prepare_slot_gemini", lambda *_a: None)
    monkeypatch.setattr(launch.token_guard, "create_snapshot", lambda *a, **kw: seen.append(kw["snapshot_rw"]) or MagicMock())
    assert launch.run_launcher([], env={}) == 0 and seen == [False] and launch.run_launcher([], env={"AGY_DOCKER_TOKEN_SNAPSHOT_RW": "1"}) == 0 and seen == [False, True]

@pytest.mark.parametrize("error", [False, True])
def test_refresh_precedes_snapshot(tmp_path, monkeypatch, error):
    from docker_launcher.agy_docker import launch
    from docker_launcher.agy_docker.slot_keepalive import KeepaliveStatus
    case, expired = _setup(tmp_path / "refresh", tmp_path / "unused"), {"access_token": "expired", "refresh_token": "synthetic", "token_type": "Bearer", "expiry": 1}
    refreshed = {**expired, "access_token": "refreshed", "expiry": 4102444800}
    _ = case.dst.write_text(json.dumps(expired)), case.dst.chmod(0o600), case.alias.symlink_to(ALIAS_TARGET)
    cfg, dec = MagicMock(name_random_bytes=2, slots_root=case.cfg.slots_root), MagicMock(kind=launch.DecisionKind.DOCKER, identity=MagicMock(slot=SLOT), slot_home=case.dst.parent.parent)
    events, snapshots = [], []
    real_snapshot, root = launch.token_guard.create_snapshot, _private_dir(tmp_path / "snapshots")
    def refresh(*args, **kwargs):
        events.append("refresh")
        if not error:
            case.dst.write_text(json.dumps(refreshed))
        return SimpleNamespace(status=KeepaliveStatus.ERROR if error else KeepaliveStatus.REFRESHED, reason="boom" if error else "ok")
    def snapshot(*args, **kwargs):
        _ = events.append("snapshot"), (snap := real_snapshot(dec.slot_home, root, **kwargs)), snapshots.append(json.loads(snap.path.read_bytes()))
        return snap
    for name, result in (("load_docker_config", cfg), ("evaluate_policy", dec), ("build_docker_argv", ["docker"]), ("_supervise", 0)):
        monkeypatch.setattr(launch, name, MagicMock(return_value=result))
    _ = monkeypatch.setattr(launch, "ensure_slot_token_fresh", refresh), monkeypatch.setattr(launch, "KeepaliveStatus", KeepaliveStatus), monkeypatch.setattr(launch.token_guard, "create_snapshot", create := MagicMock(side_effect=snapshot))
    assert launch.run_launcher([], env={"AGY_DOCKER_TOKEN_SNAPSHOT_ROOT": str(root)}) == (75 if error else 0)
    assert events == (["refresh"] if error else ["refresh", "snapshot"])
    assert snapshots == ([] if error else [{k: v for k, v in refreshed.items() if k != "refresh_token"}])
    if error:
        create.assert_not_called()

def test_token_guard_rejects_unsafe_ancestors(tmp_path, token_guard):
    _ = (parent := _private_dir(tmp_path / "p")), (gemini := _private_dir(_private_dir(parent / "slot1") / ".gemini")), (cli := _private_dir(gemini / "antigravity-cli")), (tok := gemini / "jetski-standalone-oauth-token").write_text(json.dumps(_payload(1))), tok.chmod(0o600), (cli / "antigravity-oauth-token").symlink_to(ALIAS_TARGET)
    assert token_guard.check_slot(SimpleNamespace(slots_root=parent), "slot1") is None
    parent.chmod(0o777)
    with pytest.raises(ValueError, match="SLOT_UNSAFE"):
        token_guard.check_slot(SimpleNamespace(slots_root=parent), "slot1")
    _ = parent.chmod(0o700), (link_p := tmp_path / "lp").symlink_to(parent)
    with pytest.raises(ValueError, match="SLOT_UNSAFE"):
        token_guard.check_slot(SimpleNamespace(slots_root=link_p), "slot1")

def test_create_snapshot_umask_and_root_ancestors(tmp_path, token_guard):
    _ = (parent := _private_dir(tmp_path / "p")), (snap_root := _private_dir(parent / "snaps")), (slot := _private_dir(parent / "slot1")), (gemini := _private_dir(slot / ".gemini")), (cli := _private_dir(gemini / "antigravity-cli")), (tok := gemini / "jetski-standalone-oauth-token").write_text(json.dumps(_payload(1))), tok.chmod(0o600), (cli / "antigravity-oauth-token").symlink_to(ALIAS_TARGET), (old_umask := os.umask(0o022))
    try:
        assert (((snap := token_guard.create_snapshot(slot, snap_root)).path.stat().st_mode & 0o777) == 0o600, snap.cleanup())[0]
    finally:
        _ = os.umask(old_umask), parent.chmod(0o777)
    with pytest.raises(ValueError, match="SLOT_UNSAFE"):
        token_guard.create_snapshot(slot, snap_root)
    _ = parent.chmod(0o700), (link_r := tmp_path / "lr").symlink_to(snap_root)
    with pytest.raises(ValueError, match="SLOT_UNSAFE"):
        token_guard.create_snapshot(slot, link_r)
