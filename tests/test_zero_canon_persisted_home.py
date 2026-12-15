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
        isolated_home = Path(env1["XDG_CONFIG_HOME"]).parent
        assert env1["HOME"] == str(src_home)
        assert isolated_home == (Path(str(iso1.root)) / "home").resolve()
        assert (isolated_home / ".zc-muse-ready").is_file()
        assert (isolated_home / ".config" / "muse" / "auth.json").is_file()
        assert iso1.cwd == str(tmp_path / "muse-static-cwd")

    # Turn 2 MUST succeed without [Errno 17] File exists and scrub secrets
    with zero_canon_isolation(driver, "Zero-Canon", keyed_slot_id="muse-slot-1", persist=True) as iso2:
        env2 = iso2.env(base_env)
        assert env2 is not None
        assert env2["HOME"] == env1["HOME"] == str(src_home)
        assert Path(env2["XDG_CONFIG_HOME"]).parent == isolated_home
        assert env2["MUSE_BIN_PATH"] == "/opt/bin/muse"
        assert "OPENAI_API_KEY" not in env2
        assert iso2.cwd == iso1.cwd

    # Contaminating persisted home with AGENTS.md MUST fail-closed
    (isolated_home / "AGENTS.md").write_text("forbidden", encoding="utf-8")
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, str(iso2.root))

    # Evil symlink target on Library/Keychains MUST fail-closed
    evil_target = tmp_path / "evil_kc"
    evil_target.mkdir()
    kc = isolated_home / "Library" / "Keychains"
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


def _prepare_qoder_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot_id: str
) -> Path:
    slots_root = tmp_path / "zc-slots"
    slots_root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(slots_root, 0o700)
    monkeypatch.setattr(zc_env_guard, "_FORBIDDEN_ROOTS", frozenset())
    monkeypatch.setattr(zc_env_guard, "DEFAULT_ZC_SLOTS_ROOT", slots_root)

    slot_root = slots_root / slot_id
    slot_root.mkdir(mode=0o700)
    os.chmod(slot_root, 0o700)
    qoder_dir = slot_root / ".qoder"
    qoder_dir.mkdir(mode=0o700)
    os.chmod(qoder_dir, 0o700)
    return slot_root


def _seed_empty_plugins_chain(slot_root: Path) -> Path:
    plugins_dir = slot_root / ".qoder" / "plugins"
    chain = plugins_dir / "data" / "security-scan"
    chain.mkdir(parents=True)
    for directory in (plugins_dir, plugins_dir / "data", chain):
        os.chmod(directory, 0o755)
    return chain


def test_qoder_plugins_tree_disabled_rejects_qoder_plugins_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.stdio_drivers.qoder_driver import QoderAcpDriver

    monkeypatch.delenv("BRIDGE_QODER_STERILE_RUNTIME_TREE_ENABLED", raising=False)
    slot_root = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-plugins-off")
    _seed_empty_plugins_chain(slot_root)

    driver = QoderAcpDriver()
    base_env = {"PATH": "/usr/bin:/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok-qoder"}
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, slot_root)


def test_qoder_plugins_tree_enabled_allows_empty_chain_and_rejects_abuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.stdio_drivers.qoder_driver import QoderAcpDriver

    monkeypatch.setenv("BRIDGE_QODER_STERILE_RUNTIME_TREE_ENABLED", "1")
    driver = QoderAcpDriver()
    base_env = {"PATH": "/usr/bin:/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok-qoder"}

    # Empty .qoder/plugins/data/security-scan chain is accepted
    empty_slot = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-plugins-empty")
    chain = _seed_empty_plugins_chain(empty_slot)
    assert stat.S_IMODE(chain.stat().st_mode) == 0o755
    assert stat.S_IMODE((empty_slot / ".qoder").stat().st_mode) == 0o700
    persisted = build_persisted_zc_env(driver, base_env, empty_slot)
    assert persisted is not None
    assert persisted["QODER_CONFIG_DIR"] == str(empty_slot / ".qoder")

    # root/plugins stays forbidden even with the flag ON
    root_plugins_slot = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-root-plugins")
    _seed_empty_plugins_chain(root_plugins_slot)
    root_plugins = root_plugins_slot / "plugins"
    root_plugins.mkdir(mode=0o755)
    os.chmod(root_plugins, 0o755)
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, root_plugins_slot)

    # Non-empty .qoder/plugins tree is rejected
    dirty_slot = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-plugins-dirty")
    dirty_chain = _seed_empty_plugins_chain(dirty_slot)
    (dirty_chain / "finding.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, dirty_slot)

    # Symlinked .qoder/plugins is rejected
    symlink_slot = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-plugins-symlink")
    outside_plugins = tmp_path / "outside-plugins"
    outside_plugins.mkdir(mode=0o755)
    (symlink_slot / ".qoder" / "plugins").symlink_to(outside_plugins, target_is_directory=True)
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, symlink_slot)


def test_qoder_plugins_tree_enabled_still_rejects_other_forbidden_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.stdio_drivers.qoder_driver import QoderAcpDriver

    monkeypatch.setenv("BRIDGE_QODER_STERILE_RUNTIME_TREE_ENABLED", "1")
    slot_root = _prepare_qoder_slot(tmp_path, monkeypatch, "qoder-slot-forbidden-name")
    _seed_empty_plugins_chain(slot_root)
    (slot_root / ".qoder" / "skills").mkdir(mode=0o755)
    os.chmod(slot_root / ".qoder" / "skills", 0o755)

    driver = QoderAcpDriver()
    base_env = {"PATH": "/usr/bin:/bin", "QODER_PERSONAL_ACCESS_TOKEN": "tok-qoder"}
    with pytest.raises(RuntimeError, match="zero_canon_dirty_home"):
        build_persisted_zc_env(driver, base_env, slot_root)
