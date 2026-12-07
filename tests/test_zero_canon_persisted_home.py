"""Tests for Muse static 0o555 Zero-Canon CWD and persisted keyed HOME reuse."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from adapters.stdio_drivers.muse_driver import MuseMspDriver
from core.session_plane import zc_env_guard
from core.stdio_resident.zero_canon_router import zero_canon_isolation
from core.zc_static_cwd_and_source import is_muse_driver, is_muse_static_cwd_enabled, resolve_zero_canon_cwd
from core.zero_canon_persisted_home import build_persisted_zc_env


def _seed_source_muse_home(home: Path) -> None:
    cfg = home / ".config" / "muse"
    cfg.mkdir(parents=True, mode=0o700, exist_ok=True)
    (cfg / "auth.json").write_text('{"token":"muse-secret"}', encoding="utf-8")
    (cfg / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")


def test_muse_static_cwd_off_preserves_root_and_on_uses_0555(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    static_dir = tmp_path / "static-muse-cwd"
    cfg_path = tmp_path / "dynamic_config.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("BRIDGE_MUSE_STATIC_ZC_CWD_PATH", str(static_dir))
    driver = MuseMspDriver()
    assert is_muse_driver(driver)

    # Flag OFF -> per-turn root/cwd
    monkeypatch.delenv("BRIDGE_MUSE_STATIC_ZC_CWD_ENABLED", raising=False)
    assert is_muse_static_cwd_enabled() is False
    assert resolve_zero_canon_cwd(driver, str(tmp_path / "r1")) == str(tmp_path / "r1" / "cwd")

    # Flag ON via env -> deterministic 0o555 empty CWD
    monkeypatch.setenv("BRIDGE_MUSE_STATIC_ZC_CWD_ENABLED", "1")
    assert is_muse_static_cwd_enabled() is True
    c1 = resolve_zero_canon_cwd(driver, str(tmp_path / "r1"))
    c2 = resolve_zero_canon_cwd(driver, str(tmp_path / "r2"))
    assert c1 == c2 == str(static_dir)
    assert stat.S_IMODE(static_dir.stat().st_mode) == 0o555
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            (static_dir / "leak.txt").write_text("x", encoding="utf-8")


def test_keyed_muse_zero_canon_home_reuses_without_errno17_and_blocks_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_home = tmp_path / "real_home"
    _seed_source_muse_home(src_home)
    (src_home / "Library" / "Keychains").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(src_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(src_home / ".config"))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "none.json"))
    monkeypatch.setenv("BRIDGE_MUSE_STATIC_ZC_CWD_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_MUSE_STATIC_ZC_CWD_PATH", str(tmp_path / "muse-static-cwd"))
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", tmp_path / "zc-slots")

    driver = MuseMspDriver()
    setattr(driver, "_verified_binary_path", "/opt/bin/muse")
    base_env = {"HOME": str(src_home), "XDG_CONFIG_HOME": str(src_home / ".config"), "PATH": "/usr/bin:/bin", "OPENAI_API_KEY": "secret"}

    # Turn 1 initializes home + auth.json + .zc-muse-ready
    with zero_canon_isolation(driver, "Zero-Canon", keyed_slot_id="muse-slot-1", persist=True) as iso1:
        env1 = iso1.env(base_env)
        assert env1 is not None
        assert Path(env1["HOME"]).is_relative_to(Path(str(iso1.root)))
        assert (Path(env1["HOME"]) / ".zc-muse-ready").is_file()
        assert (Path(env1["HOME"]) / ".config" / "muse" / "auth.json").is_file()
        assert iso1.cwd == str(tmp_path / "muse-static-cwd")

    # Turn 2 MUST succeed without [Errno 17] File exists and scrub secrets
    with zero_canon_isolation(driver, "Zero-Canon", keyed_slot_id="muse-slot-1", persist=True) as iso2:
        env2 = iso2.env(base_env)
        assert env2 is not None
        assert env2["HOME"] == env1["HOME"]
        assert env2["MUSE_BIN_PATH"] == "/opt/bin/muse"
        assert "OPENAI_API_KEY" not in env2
        assert iso2.cwd == iso1.cwd

    # Contaminating persisted home with AGENTS.md MUST fail-closed
    (Path(env2["HOME"]) / "AGENTS.md").write_text("forbidden", encoding="utf-8")
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, str(iso2.root))

    # Evil symlink target on Library/Keychains MUST fail-closed
    evil_target = tmp_path / "evil_kc"
    evil_target.mkdir()
    kc = Path(env2["HOME"]) / "Library" / "Keychains"
    if kc.is_symlink():
        kc.unlink()
        kc.symlink_to(evil_target)
        assert zc_env_guard.verify_zc_slot_home(Path(str(iso2.root))) == (False, "symlink_detected")


def test_keyed_qoder_zero_canon_home_allows_logs_latest_and_rejects_abuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.stdio_drivers.qoder_driver import QoderAcpDriver

    slots_root = tmp_path / "zc-slots"
    slots_root.mkdir(mode=0o700)
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", slots_root)

    driver = QoderAcpDriver()
    slot_root = slots_root / "qoder-slot-1"
    slot_root.mkdir(mode=0o700)
    base_env = {"PATH": "/usr/bin:/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok-qoder"}
    driver.build_zero_canon_env(base_env, str(slot_root))

    # qodercli creates .qoder/logs/latest -> runs/<ts> on turn 1
    run_ts = slot_root / ".qoder" / "logs" / "runs" / "2026-12-07T14-05-00"
    run_ts.mkdir(parents=True)
    latest = slot_root / ".qoder" / "logs" / "latest"
    latest.symlink_to("runs/2026-12-07T14-05-00", target_is_directory=True)

    assert zc_env_guard.verify_zc_slot_home(slot_root, base_root=slots_root) == (True, "ok")
    persisted = build_persisted_zc_env(driver, base_env, slot_root)
    assert persisted is not None
    assert persisted["QODER_CONFIG_DIR"] == str(slot_root / ".qoder")

    # Evil symlink outside runs/ MUST fail-closed
    outside = tmp_path / "outside"
    outside.mkdir()
    latest.unlink()
    latest.symlink_to(outside, target_is_directory=True)
    assert zc_env_guard.verify_zc_slot_home(slot_root, base_root=slots_root) == (False, "symlink_detected")
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, slot_root)
