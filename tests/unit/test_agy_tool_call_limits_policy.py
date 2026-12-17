"""Restartless budgets, secure config reads and the 65-call incident regression."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Import paths are restored by the repository's isolation fixture after each test.


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "bridges/agy-bridge"))
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic_config.json"))
    monkeypatch.delenv("AGY_MAX_TOOL_CALLS", raising=False)
    from agy_runtime import tool_call_limits_policy

    return tool_call_limits_policy


def _write(path: Path, value: object) -> None:
    path.write_text(json.dumps({"AGY_MAX_TOOL_CALLS": value}), encoding="utf-8")


def test_precedence_and_sources(policy: Any, tmp_path: Path) -> None:
    path = tmp_path / "dynamic_config.json"
    read = policy.read_agy_max_tool_calls_with_source
    assert read(path, environ={}) == (64, "default")
    assert read(path, environ={"AGY_MAX_TOOL_CALLS": "96"}) == (96, "env")
    _write(path, "128")
    assert read(path, environ={"AGY_MAX_TOOL_CALLS": "96"}) == (128, "dynamic")


@pytest.mark.parametrize("value", [True, False, None, 0, -1, 128.5, "128.5", "abc", "", " ", "0", "-1"])
def test_invalid_value_falls_through(policy: Any, tmp_path: Path, value: object) -> None:
    path = tmp_path / "dynamic_config.json"
    _write(path, value)
    read = policy.read_agy_max_tool_calls_with_source
    assert read(path, environ={"AGY_MAX_TOOL_CALLS": "96"}) == (96, "env")
    assert read(path, environ={"AGY_MAX_TOOL_CALLS": str(value)}) == (64, "default")


@pytest.mark.parametrize("kind", ["missing", "broken", "list", "null", "symlink", "directory", "oversize"])
def test_unsafe_config_falls_through(policy: Any, tmp_path: Path, kind: str) -> None:
    path = tmp_path / "dynamic_config.json"
    if kind == "symlink":
        target = tmp_path / "target.json"
        _write(target, 128)
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    elif kind != "missing":
        payload = {"broken": "{", "list": "[]", "null": "null", "oversize": " " * 65537}[kind]
        path.write_text(payload, encoding="utf-8")
    read = policy.read_agy_max_tool_calls_with_source
    assert read(path, environ={"AGY_MAX_TOOL_CALLS": "96"}) == (96, "env")
    assert read(path, environ={}) == (64, "default")


@pytest.mark.parametrize("value", [1, 64, 128, 256, 512, 10000, "10000"])
def test_positive_values_and_clamping(policy: Any, tmp_path: Path, value: int | str) -> None:
    path = tmp_path / "dynamic_config.json"
    expected = min(int(value), 512)
    assert policy.read_agy_max_tool_calls_with_source(path, environ={"AGY_MAX_TOOL_CALLS": str(value)}) == (expected, "env")
    _write(path, value)
    assert policy.read_agy_max_tool_calls_with_source(path, environ={}) == (expected, "dynamic")


def test_path_isolation(policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hub, agy, explicit = (tmp_path / name for name in ("hub.json", "agy.json", "explicit.json"))
    for path, value in ((hub, 256), (agy, 128), (explicit, 96)):
        _write(path, value)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(hub))
    monkeypatch.delenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH")
    assert policy.read_agy_max_tool_calls_with_source(default_root=tmp_path) == (64, "default")
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(agy))
    assert policy.read_agy_max_tool_calls_with_source(default_root=tmp_path) == (128, "dynamic")
    assert policy.read_agy_max_tool_calls(explicit) == 96
    assert policy.read_agy_max_tool_calls(default_root=tmp_path, environ={"BRIDGE_DYNAMIC_CONFIG_PATH": str(hub)}) == 64
    _write(tmp_path / "dynamic_config.json", 80)
    assert policy.read_agy_max_tool_calls(default_root=tmp_path, environ={}) == 80


@pytest.fixture
def bridge(policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_KEY", "isolated-test-key")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "hub.json"))
    monkeypatch.setenv("BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_POST_CALL_CUTOFF_ENABLED", "0")
    monkeypatch.setenv("AGY_BRIDGE_WORKSPACE", str(tmp_path / "workspace"))
    name = "agy_bridge_tool_limits_test"
    spec = importlib.util.spec_from_file_location(name, ROOT / "bridges/agy-bridge/server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_log", lambda *_a, **_kw: None)
    return module


def _turn(bridge: Any, tools: list | None = None, emitted: list | None = None) -> Any:
    return bridge._ToolTurn(
        tools or [], lambda _c: True, lambda _r: True,
        lambda calls: (emitted.extend(calls) if emitted is not None else None) or True,
    )


def test_hot_reload_turn_and_health(bridge: Any, policy: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Exercise the actual GET handler without opening a listening socket or starting workers.
    for name in ("_sqlite_health_fields", "_runtime_build_fields"):
        monkeypatch.setattr(bridge, name, lambda: {})
    monkeypatch.setattr(bridge.deadline_ingress, "health_fields", lambda: {})
    monkeypatch.setattr(bridge, "_hygiene_rt", lambda: SimpleNamespace(health_snapshot=lambda _p: {}))
    monkeypatch.setattr(bridge, "reconcile_persistent_pool", lambda *_a: None)
    monkeypatch.setattr(bridge, "_image_fallback_view", lambda: ({}, {}))
    monkeypatch.setattr(bridge, "_is_image_input_enabled", lambda: False)
    monkeypatch.setattr(bridge, "active_docker_slot_label", lambda _p: "test")
    responses: list = []
    handler = SimpleNamespace(path="/health", _send=lambda status, body, **_kw: responses.append((status, body)))
    for value in (64, 128, 96):
        _write(tmp_path / "dynamic_config.json", value)
        assert policy.read_agy_max_tool_calls() == value
        assert _turn(bridge)._max_calls == value
        bridge.Handler.do_GET(handler)
        assert responses[-1][0] == 200
        assert responses[-1][1]["max_tool_calls"] == value


@pytest.mark.parametrize("parallel", [False, True])
def test_incident_65_distinct_calls(bridge: Any, tmp_path: Path, parallel: bool) -> None:
    from core.tool_call_schema_policy import ToolCallLimitExceededError

    tools = [{"type": "function", "function": {"name": name, "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
    }}} for name in ("grep", "read")]
    calls = [{"name": "grep" if i == 0 else "read", "arguments": {"path": f"file-{i}"}} for i in range(65)]
    blocks = [{"name": "parallel", "arguments": {"tool_uses": calls}}] if parallel else calls
    payload = "\n".join("<tool_call>" + json.dumps(call) + "</tool_call>" for call in blocks)
    default_turn = _turn(bridge, tools)
    default_turn.feed(payload)
    default_turn.finish()
    if parallel:
        # The sanitizer historically slices a default-budget parallel block to 64.
        assert len(default_turn.calls) == 64
    else:
        assert isinstance(default_turn._limit_error, ToolCallLimitExceededError)
        assert default_turn._limit_error.limit == 64
    _write(tmp_path / "dynamic_config.json", 128)
    emitted: list = []
    turn = _turn(bridge, tools, emitted)
    turn.feed(payload)
    turn.finish()
    assert turn.error == ""
    assert len(turn.calls) == len(emitted) == 65
    assert [call["function"]["name"] for call in emitted] == ["grep"] + ["read"] * 64
    assert [json.loads(call["function"]["arguments"])["path"] for call in emitted] == [f"file-{i}" for i in range(65)]
