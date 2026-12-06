"""Проверки закрытого отказа, доверенного источника и singleflight reload."""

from __future__ import annotations

import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

import core.exec_profile_config as config_module
from core.exec_profile_config import ExecProfileConfigStore, hash_bearer_key

TOKEN = "private-bearer-sentinel"


def payload() -> dict[str, object]:
    return {"schema_version": "1.0", "grants": {
        hash_bearer_key(TOKEN): {"grant_id": "operator-1", "allowed_profiles": ["coder"],
                                 "allowed_cwd_roots": ["/workspace"]},
    }}


@pytest.fixture
def config(tmp_path: Path) -> tuple[Path, dict[str, str], ExecProfileConfigStore]:
    path = tmp_path / "grants.json"
    path.write_text(json.dumps(payload()))
    path.chmod(0o600)
    env = {"BRIDGE_EXEC_PROFILES_ENABLED": "1", "BRIDGE_EXEC_PROFILES_PATH": str(path),
           "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "dynamic.json")}
    return path, env, ExecProfileConfigStore(trusted_parent_check=False)


@pytest.mark.parametrize("flag", ["0", "false", "invalid", ""])
def test_off_zero_io(config, flag):
    path, env, store = config
    env["BRIDGE_EXEC_PROFILES_ENABLED"] = flag
    (path.parent / "dynamic.json").write_text('{"BRIDGE_EXEC_PROFILES_ENABLED": true}')
    with patch("os.open", side_effect=AssertionError("unexpected open")), patch.object(
        Path, "stat", side_effect=AssertionError("unexpected stat")
    ):
        assert not store.is_enabled(env)
        snapshot = store.load_snapshot(environ=env)
    assert not snapshot.enabled and not snapshot.valid and not snapshot.grants


def test_standard_zero_io(config):
    _, env, store = config
    with patch("os.open", side_effect=AssertionError("unexpected open")), patch.object(
        Path, "stat", side_effect=AssertionError("unexpected stat")
    ):
        assert not store.load_snapshot(force_elevated_check=False, environ=env).valid


def test_dynamic_off_narrows_env(config):
    path, env, store = config
    (path.parent / "dynamic.json").write_text('{"BRIDGE_EXEC_PROFILES_ENABLED": false}')
    with patch("os.open", side_effect=AssertionError("grant IO")):
        assert not store.load_snapshot(environ=env).enabled


def test_valid_snapshot_cache_and_secrets(config):
    _, env, store = config
    first = store.load_snapshot(environ=env)
    assert first.valid and first.generation == 1
    with patch("core.exec_profile_config.json.loads", side_effect=AssertionError("reparse")), \
            patch("core.exec_profile_config._read_config", wraps=config_module._read_config) as read:
        assert store.load_snapshot(environ=env) is first
        assert read.call_count == 1
    principal, grant = store.lookup_grant(first, TOKEN)
    assert principal == "grant:operator-1" and grant is not None
    assert store.lookup_grant(first, "wrong") == (None, None)
    assert TOKEN not in repr(first) and hash_bearer_key(TOKEN) not in repr(first)
    assert first.content_sha256 not in repr(first)
    with pytest.raises(TypeError):
        first.grants["bad"] = grant


def test_changed_content_ignores_mtime(config):
    path, env, store = config
    first = store.load_snapshot(environ=env)
    info = path.stat()
    path.write_text(json.dumps(payload()).replace("operator-1", "operator-2"))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    second = store.load_snapshot(environ=env)
    assert second.valid and second.generation > first.generation
    assert second.content_sha256 != first.content_sha256
    assert store.lookup_grant(second, TOKEN)[0] == "grant:operator-2"


@pytest.mark.parametrize("raw", ["{", '{"schema_version":"1.0","grants":{},"grants":{}}',
    '{"schema_version":"1.0","grants":{"x":{"grant_id":"a","grant_id":"b"}}}'])
def test_invalid_replaces_last_known_good(config, raw):
    path, env, store = config
    good = store.load_snapshot(environ=env)
    path.write_text(raw)
    bad = store.load_snapshot(environ=env)
    assert not bad.valid and bad.enabled and not bad.grants
    assert bad.generation > good.generation and bad.content_sha256 == ""
    assert store.lookup_grant(bad, TOKEN) == (None, None)
    path.write_text(json.dumps(payload()))
    restored = store.load_snapshot(environ=env)
    assert restored.valid and restored.generation > bad.generation
    assert not store.load_snapshot(force_elevated_check=False, environ=env).valid


def test_symlink_and_missing_file(config):
    path, env, store = config
    real = path.with_suffix(".real")
    path.rename(real)
    path.symlink_to(real)
    assert not store.load_snapshot(environ=env).valid
    path.unlink()
    assert not store.load_snapshot(environ=env).valid


@pytest.mark.parametrize("mode", [0o622, 0o620, 0o602])
def test_writable_file(config, mode):
    path, env, store = config
    path.chmod(mode)
    assert not store.load_snapshot(environ=env).valid


def trust_ancestors(monkeypatch, parent):
    original = os.fstat
    protected = parent.stat()

    def trusted_ancestors(fd):
        info = original(fd)
        if stat.S_ISDIR(info.st_mode) and info.st_ino != protected.st_ino:
            fields = list(info)
            fields[0] = info.st_mode & ~0o022
            fields[4] = os.geteuid()
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "fstat", trusted_ancestors)


@pytest.mark.parametrize("mode", [0o777, 0o722])
def test_writable_parent(config, mode, monkeypatch):
    path, env, _ = config
    trust_ancestors(monkeypatch, path.parent)
    store = ExecProfileConfigStore()
    assert store.load_snapshot(environ=env).valid
    path.parent.chmod(mode)
    try:
        bad = store.load_snapshot(environ=env)
        assert not bad.valid and not bad.grants
    finally:
        path.parent.chmod(0o700)


def test_default_parent_validation_accepts_trusted_chain(config, monkeypatch):
    path, env, _ = config
    trust_ancestors(monkeypatch, path.parent)
    assert ExecProfileConfigStore().load_snapshot(environ=env).valid


@pytest.mark.parametrize("change", [
    {"schema_version": "2"}, {"grants": []}, {"sensitive_roots": []},
    {"sensitive_roots": ["relative"]}, {"default_cwd": "relative"},
    {"max_active_leases": True}, {"max_cwd_waiters": -1},
    {"cwd_wait_timeout_s": float("nan")}, {"safety_cap_s": "inf"},
    {"max_grants": 0}, {"config_max_bytes": 1},
])
def test_invalid_schema(config, change):
    path, env, store = config
    path.write_text(json.dumps(payload() | change))
    assert not store.load_snapshot(environ=env).valid


@pytest.mark.parametrize("change", [
    {"allowed_profiles": ["standard"]}, {"allowed_profiles": [1]},
    {"allowed_profiles": []}, {"grant_id": " "}, {"allowed_cwd_roots": ["relative"]},
])
def test_invalid_grants(config, change):
    path, env, store = config
    data = payload()
    data["grants"] = {hash_bearer_key(TOKEN): {
        "grant_id": "operator", "allowed_profiles": ["ro"], **change}}
    path.write_text(json.dumps(data))
    assert not store.load_snapshot(environ=env).valid


@pytest.mark.parametrize("key", ["A" * 64, "a" * 63, "z" * 64])
def test_invalid_hash(config, key):
    path, env, store = config
    path.write_text(json.dumps(payload()).replace(hash_bearer_key(TOKEN), key))
    assert not store.load_snapshot(environ=env).valid


def test_limits_config_env_and_invalidation(config):
    path, env, store = config
    path.write_text(json.dumps(payload() | {"max_active_leases": 5, "safety_cap_s": 123.5}))
    first = store.load_snapshot(environ=env)
    assert first.max_active_leases == 5 and first.safety_cap_s == 123.5
    env["BRIDGE_EXEC_MAX_ACTIVE_LEASES"] = "3"
    second = store.load_snapshot(environ=env)
    assert second.max_active_leases == 3 and second.generation > first.generation
    env["BRIDGE_EXEC_MAX_ACTIVE_LEASES"] = "invalid"
    assert not store.load_snapshot(environ=env).valid


def test_bounded_read(config):
    _, env, store = config
    env["BRIDGE_EXEC_CONFIG_MAX_BYTES"] = "10"
    assert not store.load_snapshot(environ=env).valid


def test_home_not_from_forwarded_environ(config):
    _, env, store = config
    env["HOME"] = "/attacker-home"
    snapshot = store.load_snapshot(environ=env)
    assert snapshot.valid
    assert str(Path.home() / ".ssh") in snapshot.sensitive_roots
    assert all("/attacker-home" not in p for p in snapshot.sensitive_roots)


def test_concurrent_reload_parses_once(config):
    _, env, store = config
    barrier = threading.Barrier(8)
    original = json.loads

    def load():
        barrier.wait()
        return store.load_snapshot(environ=env)

    with patch("core.exec_profile_config.json.loads", wraps=original) as parse:
        with ThreadPoolExecutor(max_workers=8) as pool:
            snapshots = list(pool.map(lambda _: load(), range(8)))
        assert parse.call_count == 1
    assert all(s is snapshots[0] and s.valid and s.generation == 1 for s in snapshots)


def test_nonregular_config_never_blocks(config):
    path, env, store = config
    path.unlink()
    os.mkfifo(path, 0o600)
    assert not store.load_snapshot(environ=env).valid


def test_untrusted_file_owner(config):
    _, env, store = config
    original = os.fstat

    def wrong_owner(fd):
        info = original(fd)
        fields = list(info)
        if stat.S_ISREG(info.st_mode):
            fields[4] = os.geteuid() + 1
        return os.stat_result(fields)

    with patch("os.fstat", side_effect=wrong_owner):
        assert not store.load_snapshot(environ=env).valid
