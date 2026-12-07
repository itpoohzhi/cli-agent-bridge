"""E2E spawn-env exec-профилей: runtime-переменные сохраняются, сервисные секреты вырезаются."""

from __future__ import annotations

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from adapters.stdio_resident_adapter import StdioResidentAdapter
from adapters.stdio_resident_runtime import ResidentTrustConfig
from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_host import ExecProfileService
from core.exec_profile_policy import resolve_exec_plan
from core.exec_profile_resident import prepare_resident_chat
from core.exec_profile_types import (
    CwdFacts, ExecConfigSnapshot, ExecGrant, ExecPlan, ExecPolicyInput, ExecRequest,
)
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentExecutionTrust
from core.stdio_resident.process_io import ResidentProcessHandle
from core.stdio_resident.runtime_wire import prepare_runtime_spec
from core.stdio_resident.zero_canon_router import zero_canon_isolation

_PROFILES = ("ro", "coder", "direct-full")
_PROTO = {"codex": "codex-app-server-v2", "claude": "claude-stream-json"}
_MODEL = {"codex": "gpt-6.1-terra", "claude": "claude-sonnet-5-5"}
_ARGV = {
    "codex": ["codex", "app-server"],
    "claude": "claude --print --input-format stream-json --output-format stream-json --verbose".split(),
}
_MSGS = [{"role": "user", "content": "hi"}]
_SECRETS = {
    "BRIDGE_KEY": "s1", "DROID_DSH_BRIDGE_KEY": "s2", "BRIDGE_API_KEY": "s3",
    "INTERNAL_SERVICE_KEY": "s4", "internal_service_key": "s5", "META_API_KEY": "s6",
    "meta_api_key": "s7", "CODEX_LB_API_KEY": "s8", "CUSTOM_SERVICE_KEY": "s9",
    "custom_service_key": "s10",
}
_CODEX_KEYS = ("PATH", "HOME", "TMPDIR", "HTTP_PROXY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_HOME")
_CLAUDE_RO_KEYS = ("PATH", "CLAUDE_CODE_OAUTH_TOKEN", "HTTP_PROXY", "NO_PROXY", "TMPDIR")
_CLAUDE_KEYS = ("PATH", "HOME", "CLAUDE_CODE_OAUTH_TOKEN", "HTTP_PROXY", "TMPDIR")
_NOISO = SimpleNamespace(active=False, cwd="", argv=lambda argv, _m, _e: argv, env=lambda env: env)
_STUB = "#!/bin/sh\nprintf 'OK:%s:%s\\n' \"${HOME:-}\" \"${BRIDGE_KEY:-NONE}:${INTERNAL_SERVICE_KEY:-NONE}\"\n"


def _plan(cwd: Path, profile: str, protocol: str) -> ExecPlan:
    """Строит реальный ExecPlan через resolve_exec_plan."""
    c = str(cwd)
    policy = ExecPolicyInput(
        request=ExecRequest(profile), feature_enabled=True, snapshot_valid=True,
        config_generation=1, principal_id="principal", cwd_facts=CwdFacts(True, True, c, True),
        grant=ExecGrant("grant", frozenset(_PROFILES), (c,)),
        capabilities=lookup_backend_capabilities("stdio_resident", protocol),
    )
    plan = resolve_exec_plan(policy).plan
    assert plan is not None
    return plan


def _ident(ephemeral: bool, reason: str) -> ResidentIdentity:
    """Строит resident-идентичность для теста."""
    return ResidentIdentity("principal", "chat", ephemeral, "", "turn", "scope", "", "sid", reason)


def _adapter(kind: str, monkeypatch: pytest.MonkeyPatch) -> StdioResidentAdapter:
    """Создаёт реальный resident-адаптер Codex или Claude."""
    monkeypatch.setenv("BRIDGE_STDIO_RESIDENT_REQUIRE_AUTH", "0")
    if kind == "codex":
        monkeypatch.setenv("BRIDGE_CODEX_APP_SERVER_V2_ENABLED", "1")
        cfg = {"bridge": {"options": {"protocol": _PROTO[kind]}}}
        return StdioResidentAdapter("codex", cfg, cli_argv=list(_ARGV[kind]))
    monkeypatch.setenv("STDIO_RESIDENT_CLAUDE_CODEX_PROTOCOL_ENABLED", "1")
    cfg = {"bridge": {"options": {"protocol": _PROTO[kind], "step_dedup": "arbiter"}}}
    return StdioResidentAdapter("claude-p", cfg, cli_argv=list(_ARGV[kind]))


def _set_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str | None = None) -> dict[str, str]:
    """Выставляет runtime-переменные и сервисные секреты; возвращает runtime-часть."""
    runtime = {
        "PATH": path or os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"), "USER": "tester", "SHELL": "/bin/sh",
        "TMPDIR": str(tmp_path / "tmp"), "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "NODE_USE_ENV_PROXY": "1", "HTTP_PROXY": "http://proxy:3128",
        "HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "localhost",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth-token", "OPENAI_API_KEY": "openai-key",
        "CODEX_HOME": str(tmp_path / "codex-home"),
    }
    for key, value in {**runtime, **_SECRETS}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("BRIDGE_CODEX_STD_CLEAN_HOME", "0")
    return runtime


def _spawn(
    kind: str, profile: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, list[str], str, dict[str, str] | None]:
    """Реальные prepare_resident_chat -> prepare_runtime_spec для server exec-плана."""
    svc = ExecProfileService()
    snapshot = ExecConfigSnapshot(True, True, 1, "digest", {}, ())
    monkeypatch.setattr(svc._config, "load_snapshot", lambda **_: snapshot)
    plan = _plan(tmp_path, profile, _PROTO[kind])
    trusted = ResidentExecutionTrust(_ident(False, "zero_canon_keyed"), plan, svc.acquire_lease(plan), svc)
    adapter = _adapter(kind, monkeypatch)
    data = {"model": _MODEL[kind], "messages": _MSGS, "cwd": str(tmp_path)}
    cfg = ResidentTrustConfig(trusted_identity=trusted, require_auth=False)
    prepared = prepare_resident_chat(adapter, data, cfg)
    driver = getattr(adapter, "_driver", None)
    argv, cwd, env = prepare_runtime_spec(driver, prepared.envelope, prepared.options.argv_builder(), _NOISO)
    return driver, argv, cwd, env


def _teardown(driver: Any) -> None:
    """Чистит временный HOME Claude-драйвера, если драйвер это умеет."""
    fn = getattr(driver, "perform_turn_teardown", None)
    if callable(fn):
        fn(None, {})


def _check(env: dict[str, str] | None, runtime: dict[str, str], keys: tuple[str, ...]) -> None:
    """Runtime-ключи сохранены, секреты (вкл. lowercase) удалены, os.environ цел."""
    assert env is not None
    assert all(env[k] == runtime[k] for k in keys)
    assert not set(_SECRETS) & set(env)
    assert all(os.environ[k] == v for k, v in _SECRETS.items())


def test_sanitize_exec_spawn_env_is_pure_and_case_insensitive() -> None:
    """Чистая функция не мутирует вход и режет секреты без учёта регистра."""
    from core.exec_profile_resident import sanitize_exec_spawn_env

    src = {**_SECRETS, "PATH": "/bin", "FACTORY_API_KEY": "f"}
    out = sanitize_exec_spawn_env(src)
    assert out == {"PATH": "/bin", "FACTORY_API_KEY": "f"}
    assert set(_SECRETS) <= set(src)


@pytest.mark.parametrize("profile", _PROFILES)
def test_codex_exec_plan_spawn_env_preserves_runtime_and_strips_secrets(
    profile: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex exec-план: runtime сохранён (CLEAN_HOME=0), секреты удалены."""
    runtime = _set_env(monkeypatch, tmp_path)
    _, _, _, env = _spawn("codex", profile, tmp_path, monkeypatch)
    _check(env, runtime, _CODEX_KEYS)


@pytest.mark.parametrize("profile", _PROFILES)
def test_claude_exec_plan_spawn_env_preserves_runtime_and_strips_secrets(
    profile: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude exec-план: ro изолирует HOME/XDG, остальные сохраняют HOME; секреты удалены."""
    runtime = _set_env(monkeypatch, tmp_path)
    driver, _, _, env = _spawn("claude", profile, tmp_path, monkeypatch)
    try:
        _check(env, runtime, _CLAUDE_RO_KEYS if profile == "ro" else _CLAUDE_KEYS)
        assert env is not None
        if profile == "ro":
            assert env["HOME"] != runtime["HOME"]
            assert env["XDG_CONFIG_HOME"] != runtime["HOME"]
            assert env["XDG_CONFIG_HOME"] != runtime["XDG_CONFIG_HOME"]
    finally:
        _teardown(driver)


@pytest.mark.parametrize("kind", ["codex", "claude"])
def test_spawn_env_resolves_and_spawns_codex_and_claude_stubs(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Реальный подпроцесс-stub находится по PATH из spawn_env и не видит секретов."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / kind
    _ = stub.write_text(_STUB)
    stub.chmod(0o755)
    path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}"
    _ = _set_env(monkeypatch, tmp_path, path)
    driver, _argv, cwd, env = _spawn(kind, "ro", tmp_path, monkeypatch)
    assert env is not None
    assert shutil.which(kind, path=env["PATH"]) == str(stub)
    handle = ResidentProcessHandle.spawn([kind], cwd=cwd, env=env)
    try:
        line = str(handle.read_line(timeout_s=5.0))
        assert "OK:" in line
        assert ":NONE:NONE" in line
    finally:
        _ = handle.terminate_gracefully(0.2, timeout_s=2.0)
        _teardown(driver)


def test_zero_canon_isolation_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-Canon Codex: без exec_plan, HOME изолирован, PATH сохранён, секреты удалены."""
    zc = tmp_path / "zc-empty"
    monkeypatch.setenv("BRIDGE_ZC_STATIC_CWD_PATH", str(zc))
    runtime = _set_env(monkeypatch, tmp_path)
    adapter = _adapter("codex", monkeypatch)
    data = {"model": _MODEL["codex"], "messages": _MSGS, "cwd": str(tmp_path), "review_profile": "zero-canon"}
    cfg = ResidentTrustConfig(trusted_identity=_ident(True, "zero_canon_ephemeral"), require_auth=False)
    prepared = prepare_resident_chat(adapter, data, cfg)
    assert prepared.envelope.exec_plan is None
    driver = getattr(adapter, "_driver", None)
    with zero_canon_isolation(driver, "zero-canon") as iso:
        _, _, env = prepare_runtime_spec(driver, prepared.envelope, prepared.options.argv_builder(), iso)
        assert env is not None
        assert env["HOME"] != runtime["HOME"]
        assert env["PATH"] == runtime["PATH"]
        assert "BRIDGE_KEY" not in env
        assert "INTERNAL_SERVICE_KEY" not in env
