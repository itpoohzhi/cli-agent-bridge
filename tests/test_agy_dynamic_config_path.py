"""Regression tests for the agy-specific dynamic config path contract."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import ast
import json
import os
import plistlib
import sys
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = ROOT / "bridges" / "agy-bridge"
for _path in (ROOT, BRIDGE_DIR):
    if str(_path) not in sys.path:
        _ = sys.path.insert(0, str(_path))

from agy_runtime import deadline_ingress, long_session_config, zero_canon_profile  # noqa: E402
from core.agy_dynamic_config_path import (  # noqa: E402
    AGY_DYNAMIC_CONFIG_ENV,
    resolve_agy_dynamic_config_env_str,
    resolve_agy_dynamic_config_path,
)
from core.log_rotation_adapters import resolve_service_config_path  # noqa: E402
from core.log_rotation_policy import SERVICE_SPECS  # noqa: E402


def _write_config(path: Path, key: str, value: object) -> None:
    _ = path.write_text(json.dumps({key: value}), encoding="utf-8")


def test_env_override_is_expanded_and_raw_string_is_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC: the agy override wins and expands ~ without changing the raw env value."""
    monkeypatch.setenv("HOME", str(tmp_path))
    raw = "~/blue-green/dynamic_config.json"

    resolved = resolve_agy_dynamic_config_path(
        tmp_path / "release", {AGY_DYNAMIC_CONFIG_ENV: raw}
    )

    assert resolved == tmp_path / "blue-green" / "dynamic_config.json"
    assert resolve_agy_dynamic_config_env_str({AGY_DYNAMIC_CONFIG_ENV: raw}) == raw


@pytest.mark.parametrize("raw", ["", " ", "\t\n"])
def test_empty_agy_override_falls_back_and_ignores_hub(
    raw: str, tmp_path: Path
) -> None:
    """AC: empty/whitespace agy values never inherit the hub dynamic config."""
    env = {
        AGY_DYNAMIC_CONFIG_ENV: raw,
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "hub.json"),
    }

    assert resolve_agy_dynamic_config_path(tmp_path / "release", env) == (
        tmp_path / "release" / "dynamic_config.json"
    )
    assert resolve_agy_dynamic_config_env_str(env) == str(tmp_path / "hub.json")


def test_default_environment_is_read_at_call_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC: env=None reads os.environ on every call, not at module import."""
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "hub.json"))
    monkeypatch.delenv(AGY_DYNAMIC_CONFIG_ENV, raising=False)
    root = tmp_path / "release"
    assert resolve_agy_dynamic_config_path(root) == root / "dynamic_config.json"

    override = tmp_path / "green.json"
    monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(override))
    assert resolve_agy_dynamic_config_path(root) == override


def test_env_string_agy_precedence_and_none_fallback() -> None:
    """AC: health metadata prefers agy, then hub, then None; raw text is kept."""
    assert resolve_agy_dynamic_config_env_str({}) is None
    assert resolve_agy_dynamic_config_env_str({"BRIDGE_DYNAMIC_CONFIG_PATH": " hub.json "}) == " hub.json "
    assert resolve_agy_dynamic_config_env_str({
        AGY_DYNAMIC_CONFIG_ENV: " agy.json ",
        "BRIDGE_DYNAMIC_CONFIG_PATH": "hub.json",
    }) == " agy.json "


def test_long_session_config_reads_override_without_module_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC: long-session settings resolve the path when reading, not on import."""
    monkeypatch.delenv("AGY_BRIDGE_MAX_PROMPT_BYTES_CAP", raising=False)
    blue, green = tmp_path / "blue.json", tmp_path / "green.json"
    _write_config(blue, "max_prompt_bytes_cap", 32768)
    _write_config(green, "max_prompt_bytes_cap", 65536)
    try:
        monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(blue))
        assert long_session_config.prompt_bytes_cap() == 32768
        monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(green))
        assert long_session_config.prompt_bytes_cap() == 65536
    finally:
        long_session_config._CACHE.clear()


def test_zero_canon_reads_override_without_module_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC: Zero-Canon resolves the path at read time and honors JSON over env."""
    enabled, disabled = tmp_path / "enabled.json", tmp_path / "disabled.json"
    _write_config(enabled, "AGY_ZERO_CANON_ENABLED", True)
    _write_config(disabled, "AGY_ZERO_CANON_ENABLED", False)

    monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(enabled))
    assert zero_canon_profile.is_agy_zero_canon_enabled(environ=dict(os.environ)) is True
    monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(disabled))
    assert zero_canon_profile.is_agy_zero_canon_enabled(environ=dict(os.environ)) is False


def test_zero_canon_explicit_environ_isolates_config_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F-018a: an explicit config path is read without touching os.environ."""
    custom_cfg = tmp_path / "custom.json"
    _write_config(custom_cfg, "AGY_ZERO_CANON_ENABLED", True)
    monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(tmp_path / "process.json"))
    before = dict(os.environ)

    assert zero_canon_profile.is_agy_zero_canon_enabled(
        environ={AGY_DYNAMIC_CONFIG_ENV: str(custom_cfg)}
    ) is True
    assert dict(os.environ) == before


def test_zero_canon_empty_environ_ignores_process_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F-018b: environ={} must not leak AGY_BRIDGE_DYNAMIC_CONFIG_PATH."""
    process_cfg, default_cfg = tmp_path / "process.json", tmp_path / "release" / "dynamic_config.json"
    _write_config(process_cfg, "AGY_ZERO_CANON_ENABLED", True)
    default_cfg.parent.mkdir()
    _write_config(default_cfg, "AGY_ZERO_CANON_ENABLED", False)
    monkeypatch.setenv(AGY_DYNAMIC_CONFIG_ENV, str(process_cfg))
    monkeypatch.setattr(
        zero_canon_profile, "__file__", str(tmp_path / "release" / "agy_runtime" / "zero_canon_profile.py")
    )

    assert zero_canon_profile.is_agy_zero_canon_enabled(environ={}) is False


def test_agy_log_rotation_spec_uses_only_agy_override(tmp_path: Path) -> None:
    """AC: log rotation follows the agy variable and does not read the hub one."""
    spec = SERVICE_SPECS["agy"]
    override = tmp_path / "rotation.json"

    assert spec.config_env_var == AGY_DYNAMIC_CONFIG_ENV
    assert resolve_service_config_path(
        spec, str(tmp_path / "release"),
        {AGY_DYNAMIC_CONFIG_ENV: str(override), "BRIDGE_DYNAMIC_CONFIG_PATH": "/hub.json"},
    ) == str(override)
    assert resolve_service_config_path(
        spec, str(tmp_path / "release"), {"BRIDGE_DYNAMIC_CONFIG_PATH": "/hub.json"}
    ) == str(tmp_path / "release" / "dynamic_config.json")


def _deadline_config_path() -> object:
    deadlines = cast(dict[str, object], deadline_ingress.health_fields()["stream_deadlines"])
    return deadlines["dynamic_config_path"]


def test_deadline_health_reports_agy_path_then_legacy_hub(tmp_path: Path) -> None:
    """AC: deadline health reports agy first, hub as fallback, and None otherwise."""
    _ = deadline_ingress.resolve_resilience_config(env={
        AGY_DYNAMIC_CONFIG_ENV: str(tmp_path / "agy.json"),
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "hub.json"),
    })
    assert _deadline_config_path() == str(tmp_path / "agy.json")

    _ = deadline_ingress.resolve_resilience_config(env={"BRIDGE_DYNAMIC_CONFIG_PATH": str(tmp_path / "hub.json")})
    assert _deadline_config_path() == str(tmp_path / "hub.json")

    _ = deadline_ingress.resolve_resilience_config(env={})
    assert _deadline_config_path() is None


def test_launchd_template_pins_shared_dynamic_config() -> None:
    """AC: blue/green generations receive the same stable dynamic config path."""
    data = cast(object, plistlib.loads(
        (ROOT / "deploy" / "launchd" / "com.user.dsh-agy-generation.plist.in").read_bytes()
    ))
    assert isinstance(data, dict)
    variables = cast(dict[str, object], data["EnvironmentVariables"])
    assert isinstance(variables, dict)
    assert variables[AGY_DYNAMIC_CONFIG_ENV] == (
        "__HOME__/.dsh/bridges/agy-bridge/dynamic_config.json"
    )


def test_server_wires_agy_resolver_to_dynamic_config_path() -> None:
    """AC: server.py keeps its local path while using the agy-specific resolver."""
    tree = ast.parse((BRIDGE_DIR / "server.py").read_text(encoding="utf-8"))
    assignments = [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "DYNAMIC_CONFIG_PATH" for target in node.targets)
    ]

    assert len(assignments) == 1
    call = assignments[0].value
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    assert call.func.id == "resolve_agy_dynamic_config_path"
    assert len(call.args) == 1 and isinstance(call.args[0], ast.Name) and call.args[0].id == "ROOT"
