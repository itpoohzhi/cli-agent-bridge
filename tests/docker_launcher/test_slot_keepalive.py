import importlib
import json
import shutil
import stat
import sys
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bridges" / "agy-bridge" / "docker_launcher"))
keepalive = importlib.import_module("agy_docker.slot_keepalive")
launch = importlib.import_module("agy_docker.launch")
oauth_client = importlib.import_module("agy_docker.oauth_client")
KeepaliveStatus, TOKEN_NAME = keepalive.KeepaliveStatus, keepalive.TOKEN_NAME
NOW, SLOT = 1_800_000_000.0, "slot-a"


def token(remaining=7200, access="original"):
    return {"access_token": access, "refresh_token": "refresh-secret", "client_id": "test-client", "client_secret": "client-secret", "token_type": "Bearer", "expiry": NOW + remaining}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def snapshot(directory):
    return {str(path.relative_to(directory)): (path.stat().st_mtime_ns, mode(path), path.read_bytes() if path.is_file() else None) for path in [directory, *sorted(directory.rglob("*"))]}


def write_host(path, value):
    path.chmod(0o600)
    write_json(path, value)
    path.chmod(0o400)


def assert_mounts(slot_home, cwd, overlay):
    cfg = SimpleNamespace(docker_bin="docker", container_home="/home/agy", tmpfs_size="64m", network="none", use_proxy=False, image="agy:test")
    decision = SimpleNamespace(slot_home=slot_home, effective_cwd=cwd, mounts=(), identity=SimpleNamespace(slot=SLOT, digest="test"))
    argv = launch.build_docker_argv(cfg, decision, "agy-test", ["--version"], container_gemini_dir=overlay)
    mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
    assert f"type=bind,src={slot_home},dst={cfg.container_home},readonly" in mounts and f"type=bind,src={overlay},dst={cfg.container_home}/.gemini" in mounts


@pytest.fixture
def setup(tmp_path):
    root, home = tmp_path / "auth", tmp_path / "slot-home"
    target, host = home / ".gemini" / TOKEN_NAME, root / "profiles" / SLOT / "token.json"
    write_json(root / "state.json", {"active_id": "another-slot"})
    write_json(host, token(access="host"))
    host.chmod(0o400)
    write_json(target, token())
    refresh = Mock(return_value={"access_token": "renewed", "expires_in": 7200, "token_type": "Bearer"})
    ensure = partial(keepalive.ensure_slot_token_fresh, SLOT, home, auth_root=root, refresh_fn=refresh, now_fn=lambda: NOW)
    return SimpleNamespace(root=root, home=home, target=target, host=host, profiles=root / "profiles", backup=target.with_name(f"{TOKEN_NAME}.bak"), refresh=refresh, ensure=ensure)


def test_inactive_fresh_token_does_not_refresh_or_write_profiles(setup):
    write_json(setup.target, token(3001))
    profiles_before = snapshot(setup.profiles)
    target_before, target_mtime = setup.target.read_bytes(), setup.target.stat().st_mtime_ns
    result = setup.ensure()
    assert result.status == KeepaliveStatus.FRESH and result.token_path == setup.target
    setup.refresh.assert_not_called()
    assert (setup.target.read_bytes() == target_before and setup.target.stat().st_mtime_ns == target_mtime and not setup.backup.exists() and snapshot(setup.profiles) == profiles_before)


@pytest.mark.parametrize("remaining", [3000, 0, -1])
def test_inactive_refresh_is_atomic_and_preserves_profiles(setup, monkeypatch, remaining):
    original, real_replace = token(remaining), keepalive.os.replace
    write_json(setup.target, original)
    profiles_before, replacements = snapshot(setup.profiles), []

    def replace(source, destination):
        source, destination = Path(source), Path(destination)
        assert source != destination and source.parent == destination.parent and mode(source) == 0o600
        if destination == setup.target:
            assert read_json(destination) == original
        replacements.append(destination)
        return real_replace(source, destination)
    monkeypatch.setattr(keepalive.os, "replace", replace)
    result = setup.ensure()
    assert result.status == KeepaliveStatus.REFRESHED and result.expiry_epoch == NOW + 7200
    setup.refresh.assert_called_once_with("refresh-secret", client_id="test-client", client_secret="client-secret")
    assert (replacements == [setup.backup, setup.target] and read_json(setup.backup) == original
            and read_json(setup.target)["access_token"] == "renewed" and mode(setup.backup) == mode(setup.target) == 0o600 and snapshot(setup.profiles) == profiles_before)


def test_corrupt_slot_recovers_from_backup_before_host_profile(setup):
    setup.target.write_text("{broken", encoding="utf-8")
    backup, profiles_before = token(access="backup"), snapshot(setup.profiles)
    write_json(setup.backup, backup)
    assert setup.ensure().status == KeepaliveStatus.FRESH and read_json(setup.target) == backup and mode(setup.target) == 0o600
    setup.refresh.assert_not_called()
    assert snapshot(setup.profiles) == profiles_before


@pytest.mark.parametrize("backup_state", ["missing", "corrupt"])
def test_corrupt_slot_recovers_expired_read_only_host_token(setup, backup_state):
    setup.target.write_text("{broken", encoding="utf-8")
    if backup_state == "corrupt":
        setup.backup.write_text("{broken", encoding="utf-8")
    expired = token(-60, access="expired-host")
    write_host(setup.host, expired)
    profiles_before = snapshot(setup.profiles)
    assert setup.ensure().status == KeepaliveStatus.REFRESHED
    setup.refresh.assert_called_once_with("refresh-secret", client_id="test-client", client_secret="client-secret")
    assert (read_json(setup.backup) == expired and read_json(setup.target)["access_token"] == "renewed" and mode(setup.backup) == mode(setup.target) == 0o600 and snapshot(setup.profiles) == profiles_before)


@pytest.mark.parametrize(("remaining", "expected", "reason"), [(7200, KeepaliveStatus.SYNCED, ""), (-1, KeepaliveStatus.ERROR, "owned_by_host_active_id")])
def test_active_slot_uses_host_without_refreshing(setup, remaining, expected, reason):
    write_json(setup.root / "state.json", {"active_id": SLOT})
    host_token = token(remaining, access="host-owned")
    write_host(setup.host, host_token)
    profiles_before, target_before = snapshot(setup.profiles), setup.target.read_bytes()
    result = setup.ensure()
    assert result.status == expected and result.reason == reason
    setup.refresh.assert_not_called()
    assert snapshot(setup.profiles) == profiles_before
    if expected == KeepaliveStatus.SYNCED:
        assert read_json(setup.target) == host_token and mode(setup.target) == 0o600
    else:
        assert setup.target.read_bytes() == target_before


@pytest.mark.parametrize("allow_missing", [False, True])
def test_missing_state_requires_explicit_opt_in(setup, allow_missing):
    (setup.root / "state.json").unlink()
    write_json(setup.target, token(-1))
    profiles_before, target_before = snapshot(setup.profiles), setup.target.read_bytes()
    result = setup.ensure(allow_missing_state=allow_missing)
    assert snapshot(setup.profiles) == profiles_before
    if allow_missing:
        assert result.status == KeepaliveStatus.REFRESHED and read_json(setup.target)["access_token"] == "renewed" and mode(setup.backup) == mode(setup.target) == 0o600
        setup.refresh.assert_called_once()
    else:
        assert result.status == KeepaliveStatus.ERROR and result.reason == "active_id_unknown" and setup.target.read_bytes() == target_before
        setup.refresh.assert_not_called()


def test_container_directory_has_private_sanitized_token(setup, tmp_path):
    original, profiles_before, target_before = read_json(setup.target), snapshot(setup.profiles), setup.target.read_bytes()
    directory = keepalive.prepare_container_gemini_dir(setup.home, parent_dir=tmp_path)
    assert directory.parent == tmp_path and directory != setup.target.parent and mode(directory) == 0o700 and mode(directory / TOKEN_NAME) == 0o600
    exported = read_json(directory / TOKEN_NAME)
    for key in ("access_token", "token_type", "expiry"):
        assert exported[key] == original[key]
    assert ("refresh_token" not in exported and "client_secret" not in exported and setup.target.read_bytes() == target_before and snapshot(setup.profiles) == profiles_before)
    setup.refresh.assert_not_called()


def test_nested_container_export_excludes_secrets_at_both_levels(setup, tmp_path):
    original = {"auth_method": "oauth", "id_token_email": "u@example.com", "refresh_token": "outer-refresh", "client_secret": "outer-secret",
                "arbitrary": {"refresh_token": "hidden-refresh", "client_secret": "hidden-secret"}, "token": token(access="nested-access")}
    write_json(setup.target, original)
    directory = keepalive.prepare_container_gemini_dir(setup.home, parent_dir=tmp_path)
    exported = read_json(directory / TOKEN_NAME)
    assert exported == {"auth_method": "oauth", "id_token_email": "u@example.com", "token": {"access_token": "nested-access", "token_type": "Bearer", "expiry": NOW + 7200}}
    for value in (exported, exported["token"]):
        assert "refresh_token" not in value and "client_secret" not in value


def test_build_docker_argv_mounts_slot_home_readonly_and_gemini_overlay(tmp_path):
    slot_home = tmp_path / "slot-home"
    write_json(slot_home / ".gemini" / TOKEN_NAME, token())
    overlay = keepalive.prepare_container_gemini_dir(slot_home, parent_dir=tmp_path)
    assert_mounts(slot_home, tmp_path, overlay)
    assert "refresh_token" not in read_json(overlay / TOKEN_NAME)


@pytest.mark.parametrize("flag", ("AGY_DOCKER_SKIP_KEEPALIVE", "AGY_DOCKER_KEEPALIVE_OFF"))
def test_keepalive_off_flags_still_mask_backup_refresh_token(tmp_path, flag):
    slot_home, backup = tmp_path / "slot-home", tmp_path / "slot-home" / ".gemini" / f"{TOKEN_NAME}.bak"
    write_json(backup, {"refresh_token": "SECRET-BAK-REFRESH"})
    overlay = launch._prepare_slot_gemini(SimpleNamespace(slot_home=slot_home), {flag: "1"})
    try:
        assert (overlay is not None and overlay.is_dir() and overlay.resolve() != backup.parent.resolve() and mode(overlay) == 0o700
                and not (slot_home / ".gemini" / TOKEN_NAME).exists()
                and not (overlay / backup.name).exists() and list(overlay.iterdir()) == [])
        assert all(b"SECRET-BAK-REFRESH" not in path.read_bytes() for path in overlay.rglob("*") if path.is_file())
        assert_mounts(slot_home, tmp_path, overlay)
        assert read_json(backup)["refresh_token"] == "SECRET-BAK-REFRESH"
    finally:
        if overlay is not None:
            shutil.rmtree(overlay)


@pytest.mark.parametrize("override", [None, "ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR", "AGY_AUTH_ROOT"])
def test_default_auth_root_and_environment_overrides(setup, tmp_path, monkeypatch, override):
    for name in ("HOME", "AGY_REAL_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR", "AGY_AUTH_ROOT"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / ("override" if override else ".config/antigravity-account-switch")
    if override:
        monkeypatch.setenv(override, str(root))
    write_json(root / "state.json", {"active_id": SLOT})
    write_json(root / "profiles" / SLOT / "token.json", token(access="resolved-host"))
    result = keepalive.ensure_slot_token_fresh(SLOT, setup.home, refresh_fn=setup.refresh, now_fn=lambda: NOW)
    assert result.status == KeepaliveStatus.SYNCED and read_json(setup.target) == token(access="resolved-host")
    setup.refresh.assert_not_called()


@pytest.mark.parametrize("expired", [False, True])
def test_nested_wrapper_validation_keepalive_and_export(setup, tmp_path, expired):
    token_inner = {"access_token": "tok", "expiry": "2099-01-01T00:00:00Z", "refresh_token": "ref", "token_type": "Bearer", "expires_in": 123}
    original, tok_path = {"auth_method": "oauth", "id_token_email": "u@example.com", "token": token_inner}, tmp_path / "tok.json"
    write_json(tok_path, original)
    assert keepalive._valid_token(tok_path) == original
    updated = {**original, "token": {**token_inner, "expiry": "2000-01-01T00:00:00Z"}} if expired else original
    write_json(setup.target, updated)
    result, current = setup.ensure(), read_json(setup.target)
    assert result.status == (KeepaliveStatus.REFRESHED if expired else KeepaliveStatus.FRESH)
    assert (current.keys() == original.keys() and isinstance(current["token"], dict)
            and current["auth_method"] == "oauth" and current["id_token_email"] == "u@example.com"
            and current["token"]["access_token"] == ("renewed" if expired else "tok")
            and current["token"]["refresh_token"] == "ref" and current["token"]["token_type"] == "Bearer"
            and current["token"]["expires_in"] == (7200 if expired else 123))
    if expired:
        setup.refresh.assert_called_once()
        assert result.expiry_epoch == NOW + 7200 and read_json(setup.backup) == updated
        expiry = datetime.fromtimestamp(NOW + 7200, timezone.utc).isoformat().replace("+00:00", "Z")
        assert current["token"]["expiry"] == expiry
    else:
        setup.refresh.assert_not_called()
        assert current == original
    before, directory = setup.target.read_bytes(), keepalive.prepare_container_gemini_dir(setup.home, parent_dir=tmp_path)
    expected = {**current, "token": dict(current["token"])}
    for key in ("refresh_token", "expires_in"):
        expected["token"].pop(key)
    assert read_json(directory / TOKEN_NAME) == expected and setup.target.read_bytes() == before


@pytest.mark.parametrize("expiry", [True, False, "invalid", "2027-01-15T10:00:00"])
def test_expiry_validation_and_naive_utc(setup, monkeypatch, expiry):
    monkeypatch.setenv("TZ", "Etc/GMT+9")
    write_json(setup.target, {**token(-1), "expiry": expiry})
    valid = expiry == "2027-01-15T10:00:00"
    assert keepalive._valid_token(setup.target) == (read_json(setup.target) if valid else None)
    if not valid:
        write_host(setup.host, {**token(-1), "expiry": expiry})
    result = setup.ensure()
    assert result.status == (KeepaliveStatus.FRESH if valid else KeepaliveStatus.ERROR)
    if valid:
        assert result.expiry_epoch == datetime(2027, 1, 15, 10, 0, tzinfo=timezone.utc).timestamp()
    else:
        assert result.reason == "token_unavailable"
    setup.refresh.assert_not_called()


def test_millisecond_expiry_and_token_type_fallback(setup):
    write_json(setup.target, {**{k: v for k, v in token().items() if k != "expiry"}, "expiry_date": (NOW + 7200) * 1000})
    assert setup.ensure().expiry_epoch == NOW + 7200
    setup.refresh.assert_not_called()
    write_json(setup.target, {**token(-1), "token_type": "Custom"})
    setup.refresh.return_value = {"access_token": "renewed", "expires_in": 7200}
    assert setup.ensure().status == KeepaliveStatus.REFRESHED and read_json(setup.target)["token_type"] == "Custom"


def test_real_home_ignores_container_home(setup, tmp_path, monkeypatch):
    real_root = tmp_path / "real-home"
    monkeypatch.setenv("HOME", "/tmp/zc-test")
    for name in ("AGY_REAL_HOME", "AGY_AUTH_ROOT", "ANTIGRAVITY_ACCOUNT_SWITCH_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oauth_client, "_real_home", lambda _env: real_root)
    monkeypatch.setattr(keepalive, "_real_home", lambda _env: real_root)
    root = real_root / ".config/antigravity-account-switch"
    write_json(root / "state.json", {"active_id": SLOT})
    write_json(root / "profiles" / SLOT / "token.json", token(access="real-host"))
    assert oauth_client.resolve_oauth_client({}, real_home=real_root) == oauth_client.resolve_oauth_client({})
    result = keepalive.ensure_slot_token_fresh(SLOT, setup.home, real_home=real_root, refresh_fn=setup.refresh, now_fn=lambda: NOW)
    assert result.status == KeepaliveStatus.SYNCED
    assert read_json(setup.target) == token(access="real-host")
    setup.refresh.assert_not_called()


def test_sanitize_token_bytes_strips_outer_and_nested_secrets():
    original = {"auth_method": "oauth", "id_token_email": "u@example.com", "refresh_token": "outer-refresh",
                "client_secret": "outer-secret", "token": token(access="nested-access")}
    sanitized = keepalive.sanitize_token_bytes(json.dumps(original).encode("utf-8"))
    assert json.loads(sanitized) == {"auth_method": "oauth", "id_token_email": "u@example.com",
                                   "token": {"access_token": "nested-access", "token_type": "Bearer", "expiry": NOW + 7200}}
    assert b"refresh_token" not in sanitized and b"client_secret" not in sanitized
