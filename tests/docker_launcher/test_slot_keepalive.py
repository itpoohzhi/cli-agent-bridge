import importlib
import json
import shutil
import stat
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bridges" / "agy-bridge" / "docker_launcher"))

keepalive = importlib.import_module("agy_docker.slot_keepalive")
launch = importlib.import_module("agy_docker.launch")
KeepaliveStatus = keepalive.KeepaliveStatus
TOKEN_NAME = keepalive.TOKEN_NAME
NOW = 1_800_000_000.0
SLOT = "slot-a"


def token(remaining=7200, access="original"):
    return {
        "access_token": access,
        "refresh_token": "refresh-secret",
        "client_id": "test-client",
        "client_secret": "client-secret",
        "token_type": "Bearer",
        "expiry": NOW + remaining,
    }


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def snapshot(directory):
    paths = [directory, *sorted(directory.rglob("*"))]
    return {
        str(path.relative_to(directory)): (
            path.stat().st_mtime_ns,
            mode(path),
            path.read_bytes() if path.is_file() else None,
        )
        for path in paths
    }


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "auth"
    home = tmp_path / "slot-home"
    target = home / ".gemini" / TOKEN_NAME
    host = root / "profiles" / SLOT / "token.json"
    write_json(root / "state.json", {"active_id": "another-slot"})
    write_json(host, token(access="host"))
    host.chmod(0o400)
    write_json(target, token())
    refresh = Mock(return_value={
        "access_token": "renewed", "expires_in": 7200, "token_type": "Bearer",
    })
    ensure = partial(
        keepalive.ensure_slot_token_fresh,
        SLOT, home, auth_root=root, refresh_fn=refresh, now_fn=lambda: NOW,
    )
    return SimpleNamespace(
        root=root, home=home, target=target, host=host,
        profiles=root / "profiles",
        backup=target.with_name(f"{TOKEN_NAME}.bak"),
        refresh=refresh, ensure=ensure,
    )


def test_inactive_fresh_token_does_not_refresh_or_write_profiles(setup):
    write_json(setup.target, token(3001))
    profiles_before = snapshot(setup.profiles)
    target_before = setup.target.read_bytes()
    target_mtime = setup.target.stat().st_mtime_ns
    result = setup.ensure()
    assert result.status == KeepaliveStatus.FRESH
    assert result.token_path == setup.target
    setup.refresh.assert_not_called()
    assert setup.target.read_bytes() == target_before
    assert setup.target.stat().st_mtime_ns == target_mtime
    assert not setup.backup.exists()
    assert snapshot(setup.profiles) == profiles_before


@pytest.mark.parametrize("remaining", [3000, 0, -1])
def test_inactive_refresh_is_atomic_and_preserves_profiles(
    setup, monkeypatch, remaining,
):
    original = token(remaining)
    write_json(setup.target, original)
    profiles_before = snapshot(setup.profiles)
    replacements = []
    real_replace = keepalive.os.replace

    def replace(source, destination):
        source, destination = Path(source), Path(destination)
        assert source != destination
        assert source.parent == destination.parent
        assert mode(source) == 0o600
        if destination == setup.target:
            assert read_json(destination) == original
        replacements.append(destination)
        return real_replace(source, destination)

    monkeypatch.setattr(keepalive.os, "replace", replace)
    result = setup.ensure()
    assert result.status == KeepaliveStatus.REFRESHED
    assert result.expiry_epoch == NOW + 7200
    setup.refresh.assert_called_once_with(
        "refresh-secret", client_id="test-client", client_secret="client-secret",
    )
    assert replacements == [setup.backup, setup.target]
    assert read_json(setup.backup) == original
    assert read_json(setup.target)["access_token"] == "renewed"
    assert mode(setup.backup) == mode(setup.target) == 0o600
    assert snapshot(setup.profiles) == profiles_before


def test_corrupt_slot_recovers_from_backup_before_host_profile(setup):
    setup.target.write_text("{broken", encoding="utf-8")
    backup = token(access="backup")
    write_json(setup.backup, backup)
    profiles_before = snapshot(setup.profiles)
    result = setup.ensure()
    assert result.status == KeepaliveStatus.FRESH
    assert read_json(setup.target) == backup
    assert mode(setup.target) == 0o600
    setup.refresh.assert_not_called()
    assert snapshot(setup.profiles) == profiles_before


@pytest.mark.parametrize("backup_state", ["missing", "corrupt"])
def test_corrupt_slot_recovers_expired_read_only_host_token(setup, backup_state):
    setup.target.write_text("{broken", encoding="utf-8")
    if backup_state == "corrupt":
        setup.backup.write_text("{broken", encoding="utf-8")
    setup.host.chmod(0o600)
    expired = token(-60, access="expired-host")
    write_json(setup.host, expired)
    setup.host.chmod(0o400)
    profiles_before = snapshot(setup.profiles)
    result = setup.ensure()
    assert result.status == KeepaliveStatus.REFRESHED
    setup.refresh.assert_called_once_with(
        "refresh-secret", client_id="test-client", client_secret="client-secret",
    )
    assert read_json(setup.backup) == expired
    assert read_json(setup.target)["access_token"] == "renewed"
    assert mode(setup.backup) == mode(setup.target) == 0o600
    assert snapshot(setup.profiles) == profiles_before


@pytest.mark.parametrize(
    ("remaining", "expected", "reason"),
    [
        (7200, KeepaliveStatus.SYNCED, ""),
        (-1, KeepaliveStatus.ERROR, "owned_by_host_active_id"),
    ],
)
def test_active_slot_uses_host_without_refreshing(
    setup, remaining, expected, reason,
):
    write_json(setup.root / "state.json", {"active_id": SLOT})
    setup.host.chmod(0o600)
    host_token = token(remaining, access="host-owned")
    write_json(setup.host, host_token)
    setup.host.chmod(0o400)
    profiles_before = snapshot(setup.profiles)
    target_before = setup.target.read_bytes()
    result = setup.ensure()
    assert result.status == expected
    assert result.reason == reason
    setup.refresh.assert_not_called()
    assert snapshot(setup.profiles) == profiles_before
    if expected == KeepaliveStatus.SYNCED:
        assert read_json(setup.target) == host_token
        assert mode(setup.target) == 0o600
    else:
        assert setup.target.read_bytes() == target_before


@pytest.mark.parametrize("allow_missing", [False, True])
def test_missing_state_requires_explicit_opt_in(setup, allow_missing):
    (setup.root / "state.json").unlink()
    write_json(setup.target, token(-1))
    profiles_before = snapshot(setup.profiles)
    target_before = setup.target.read_bytes()
    result = setup.ensure(allow_missing_state=allow_missing)
    assert snapshot(setup.profiles) == profiles_before
    if allow_missing:
        assert result.status == KeepaliveStatus.REFRESHED
        assert read_json(setup.target)["access_token"] == "renewed"
        assert mode(setup.backup) == mode(setup.target) == 0o600
        setup.refresh.assert_called_once()
    else:
        assert result.status == KeepaliveStatus.ERROR
        assert result.reason == "active_id_unknown"
        assert setup.target.read_bytes() == target_before
        setup.refresh.assert_not_called()


def test_container_directory_has_private_sanitized_token(setup, tmp_path):
    original = read_json(setup.target)
    profiles_before = snapshot(setup.profiles)
    target_before = setup.target.read_bytes()
    directory = keepalive.prepare_container_gemini_dir(
        setup.home, parent_dir=tmp_path,
    )
    assert directory.parent == tmp_path
    assert directory != setup.target.parent
    assert mode(directory) == 0o700
    exported_path = directory / TOKEN_NAME
    assert mode(exported_path) == 0o600
    exported = read_json(exported_path)
    assert exported["access_token"] == original["access_token"]
    assert exported["token_type"] == original["token_type"]
    assert exported["expiry"] == original["expiry"]
    assert "refresh_token" not in exported
    assert "client_secret" not in exported
    assert setup.target.read_bytes() == target_before
    assert snapshot(setup.profiles) == profiles_before
    setup.refresh.assert_not_called()


def test_build_docker_argv_mounts_slot_home_readonly_and_gemini_overlay(tmp_path):
    slot_home = tmp_path / "slot-home"
    write_json(slot_home / ".gemini" / TOKEN_NAME, token())
    ephemeral_gemini = keepalive.prepare_container_gemini_dir(
        slot_home, parent_dir=tmp_path,
    )
    cfg = SimpleNamespace(
        docker_bin="docker", container_home="/home/agy", tmpfs_size="64m",
        network="none", use_proxy=False, image="agy:test",
    )
    decision = SimpleNamespace(
        slot_home=slot_home, effective_cwd=tmp_path, mounts=(),
        identity=SimpleNamespace(slot=SLOT, digest="test"),
    )
    argv = launch.build_docker_argv(
        cfg, decision, "agy-test", ["--version"],
        container_gemini_dir=ephemeral_gemini,
    )
    mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
    assert f"type=bind,src={slot_home},dst={cfg.container_home},readonly" in mounts
    assert (
        f"type=bind,src={ephemeral_gemini},dst={cfg.container_home}/.gemini"
    ) in mounts
    assert "refresh_token" not in read_json(ephemeral_gemini / TOKEN_NAME)


@pytest.mark.parametrize("flag", ("AGY_DOCKER_SKIP_KEEPALIVE", "AGY_DOCKER_KEEPALIVE_OFF"))
def test_keepalive_off_flags_still_mask_backup_refresh_token(tmp_path, flag):
    slot_home = tmp_path / "slot-home"
    backup = slot_home / ".gemini" / f"{TOKEN_NAME}.bak"
    write_json(backup, {"refresh_token": "SECRET-BAK-REFRESH"})
    cfg = SimpleNamespace(
        docker_bin="docker", container_home="/home/agy", tmpfs_size="64m",
        network="none", use_proxy=False, image="agy:test",
    )
    decision = SimpleNamespace(
        slot_home=slot_home, effective_cwd=tmp_path, mounts=(),
        identity=SimpleNamespace(slot=SLOT, digest="test"),
    )
    overlay_dir = launch._prepare_slot_gemini(decision, {flag: "1"})
    try:
        assert overlay_dir is not None
        assert overlay_dir.is_dir()
        assert overlay_dir.resolve() != backup.parent.resolve()
        assert mode(overlay_dir) == 0o700
        assert not (slot_home / ".gemini" / TOKEN_NAME).exists()
        assert not (overlay_dir / backup.name).exists()
        assert list(overlay_dir.iterdir()) == []
        assert all(
            b"SECRET-BAK-REFRESH" not in path.read_bytes()
            for path in overlay_dir.rglob("*") if path.is_file()
        )
        argv = launch.build_docker_argv(
            cfg, decision, "agy-test", ["--version"],
            container_gemini_dir=overlay_dir,
        )
        mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
        assert f"type=bind,src={slot_home},dst={cfg.container_home},readonly" in mounts
        assert f"type=bind,src={overlay_dir},dst={cfg.container_home}/.gemini" in mounts
        assert read_json(backup)["refresh_token"] == "SECRET-BAK-REFRESH"
    finally:
        if overlay_dir is not None:
            shutil.rmtree(overlay_dir)
