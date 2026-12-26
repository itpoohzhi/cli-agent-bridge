"""L1/L2 parity: защита B-05 и изоляция конфигов для 3 реальных контуров (AD-003, W18)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core.recovery_flags import read_envelope_conflict_guard_enabled
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.tool_emulation import LiveParserError, build_tool_schemas
from core.tool_mode import NormalizerModeSpec, ToolMode
from core.tool_post_call_policy import PostCallPolicy

_ROOT = Path(__file__).resolve().parents[1]
_CLAUDE_PATH = _ROOT / "bridges" / "claude-p-bridge" / "server.py"
_AGY_PATH = _ROOT / "bridges" / "agy-bridge" / "server.py"
_HUB_ENV, _AGY_ENV = "BRIDGE_DYNAMIC_CONFIG_PATH", "AGY_BRIDGE_DYNAMIC_CONFIG_PATH"
_HUB_CUTOFF = "BRIDGE_POST_CALL_CUTOFF_ENABLED"
_HUB_TAIL, _AGY_TAIL = "BRIDGE_POST_CALL_TAIL_SCAN_ENABLED", "BRIDGE_AGY_POST_CALL_TAIL_SCAN_ENABLED"
_HUB_GUARD, _AGY_GUARD = "BRIDGE_ENVELOPE_CONFLICT_GUARD_ENABLED", "BRIDGE_AGY_ENVELOPE_CONFLICT_GUARD_ENABLED"
_PATH_SCHEMA: dict[str, object] = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
_TOOLS: list[dict[str, object]] = [
    {"type": "function", "function": {"name": name, "parameters": _PATH_SCHEMA}}
    for name in ("read_file", "write_file")
]
_SCHEMAS = cast("dict[str, object]", build_tool_schemas(_TOOLS))
_CALL_1 = '<tool_call>{"name":"read_file","arguments":{"path":"src/a.py"}}</tool_call>'
_ORPHAN = "ok </tool_call> tail "
_CALL_2 = '<tool_call>{"name":"write_file","arguments":{"path":"src/b.py"}}</tool_call>'
_PAYLOAD = _CALL_1 + _ORPHAN + _CALL_2
_CHUNK_SETS = ((_PAYLOAD,), (_CALL_1, _ORPHAN, _CALL_2))


def _load_server(name: str, path: Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    if "agy" in name:
        os.environ.setdefault("AGY_BRIDGE_KEY", "test-key-policy-parity")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _claude_srv() -> Any:
    return _load_server("claude_p_bridge_server_policy_parity", _CLAUDE_PATH)


def _agy_srv() -> Any:
    return _load_server("agy_bridge_server_policy_parity", _AGY_PATH)


def _write_json(path: Path, payload: object) -> Path:
    _ = path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def _clear_flag_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (_HUB_ENV, _AGY_ENV, _HUB_CUTOFF, _HUB_TAIL, _AGY_TAIL, _HUB_GUARD, _AGY_GUARD):
        monkeypatch.delenv(key, raising=False)


def _call_name(call: object) -> str:
    return str(cast("dict[str, Any]", cast("dict[str, Any]", call)["function"])["name"])


def _spy_normalizer(norm: Any) -> list[LiveParserError]:
    caught: list[LiveParserError] = []

    def _wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except LiveParserError as exc:
                caught.append(exc)
                raise

        return _inner

    norm.feed_text, norm.finish = _wrap(norm.feed_text), _wrap(norm.finish)
    return caught


def _run_live_bridge(chunks: tuple[str, ...], tail_scan: bool) -> tuple[list[str], LiveParserError | None]:
    bridge = LiveToolStreamBridge.from_policy(
        emulate_tools=True, sse_writer=None, tool_schemas=_SCHEMAS,
        post_call_policy=PostCallPolicy(cutoff_enabled=True, tail_scan_enabled=tail_scan),
    )
    try:
        for chunk in chunks:
            assert bridge.on_sse_event("content", chunk)
        return [c.function.name for c in bridge.finalize().tool_calls], None
    except LiveParserError as exc:
        norm = bridge._normalizer
        return [str(cast("dict[str, Any]", c)["name"]) for c in (norm.tool_calls if norm else ())], exc


def _run_agy_turn(
    chunks: tuple[str, ...], tail_scan: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], LiveParserError | None, str]:
    srv = _agy_srv()
    _clear_flag_env(monkeypatch)
    agy_cfg = _write_json(tmp_path / "agy.json", {_HUB_CUTOFF: True, _AGY_TAIL: tail_scan})
    hub_cfg = _write_json(tmp_path / "hub.json", {_HUB_CUTOFF: True, _HUB_TAIL: not tail_scan, _AGY_TAIL: not tail_scan})
    monkeypatch.setenv(_AGY_ENV, str(agy_cfg))
    monkeypatch.setenv(_HUB_ENV, str(hub_cfg))
    monkeypatch.setattr(srv, "DYNAMIC_CONFIG_PATH", agy_cfg)
    srv._GUARD_FLAGS_STORE.refresh()
    try:
        calls: list[dict[str, object]] = []
        turn = srv._ToolTurn(_TOOLS, lambda _t: True, lambda _t: True, lambda b: calls.extend(b) or True)
        pol = turn._normalizer._post_call_policy
        assert pol.cutoff_enabled is True and pol.tail_scan_enabled is tail_scan
        caught = _spy_normalizer(turn._normalizer)
        for chunk in chunks:
            _ = turn.feed(chunk)
        turn.finish()
        return [_call_name(c) for c in calls], (caught[0] if caught else None), str(turn.error)
    finally:
        monkeypatch.undo()
        srv._GUARD_FLAGS_STORE.refresh()


def _run_claude_execution(
    chunks: tuple[str, ...], tail_scan: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], LiveParserError | None]:
    srv = _claude_srv()
    _clear_flag_env(monkeypatch)
    hub_cfg = _write_json(tmp_path / "hub.json", {_HUB_CUTOFF: True, _HUB_TAIL: tail_scan})
    agy_cfg = _write_json(tmp_path / "agy.json", {_HUB_CUTOFF: True, _HUB_TAIL: not tail_scan, _AGY_TAIL: not tail_scan})
    monkeypatch.setenv(_HUB_ENV, str(hub_cfg))
    monkeypatch.setenv(_AGY_ENV, str(agy_cfg))
    calls: list[dict[str, object]] = []
    cb = SimpleNamespace(
        on_text=lambda _t: True, on_reasoning=lambda _r: True,
        on_tool_call=lambda c: calls.append(c) or True, keepalive=None,
    )
    ex = srv._Execution(SimpleNamespace(), cb, NormalizerModeSpec(ToolMode.EMULATE), _TOOLS)
    pol = ex.normalizer._post_call_policy
    assert pol.cutoff_enabled is True and pol.tail_scan_enabled is tail_scan
    try:
        for chunk in chunks:
            ex.normalizer.feed_text(chunk)
        ex.normalizer.finish()
    except LiveParserError as exc:
        return [_call_name(c) for c in calls], exc
    return [_call_name(c) for c in calls], None


def _imported_module_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return names


def test_claude_p_bridge_isolated_from_agy_config_and_guard_module() -> None:
    source = _CLAUDE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_CLAUDE_PATH))
    assert not [name for name in _imported_module_names(tree) if "agy_tool_guard_flags" in name]
    assert _AGY_ENV not in source and _AGY_TAIL not in source
    assert callable(cast("Callable[..., bool]", _claude_srv().read_post_call_tail_scan_enabled))


def test_claude_p_tail_scan_reader_own_hub_config_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = cast("Callable[..., bool]", _claude_srv().read_post_call_tail_scan_enabled)
    _clear_flag_env(monkeypatch)
    absent = tmp_path / "absent.json"
    agy_cfg = _write_json(tmp_path / "agy.json", {_HUB_TAIL: True, _AGY_TAIL: True})
    monkeypatch.setenv(_HUB_ENV, str(absent))
    monkeypatch.setenv(_AGY_ENV, str(agy_cfg))
    assert reader() is False

    hub_cfg = _write_json(tmp_path / "hub.json", {_HUB_TAIL: True})
    monkeypatch.setenv(_HUB_ENV, str(hub_cfg))
    assert reader() is True

    _ = _write_json(hub_cfg, {_AGY_TAIL: True})
    assert reader() is False

    _ = _write_json(hub_cfg, {_HUB_TAIL: False})
    monkeypatch.setenv(_HUB_TAIL, "true")
    assert reader() is False

    _ = _write_json(hub_cfg, "{corrupt-json")
    assert reader() is False

    monkeypatch.setenv(_HUB_ENV, str(absent))
    assert reader() is True


@pytest.mark.parametrize(
    ("config", "env_value", "expected"),
    [
        (None, None, True), (None, "false", False), (None, "0", False), (None, "true", True), (None, "garbage", True),
        ({}, None, True), ({_HUB_GUARD: False}, None, False), ({_HUB_GUARD: True}, None, True),
        ({_HUB_GUARD: True}, "false", False), ({_HUB_GUARD: False}, "true", False),
        ({_HUB_GUARD: "false"}, None, True), ({_AGY_GUARD: False}, None, True),
        ("{corrupt-json", None, True), ("{corrupt-json", "off", False),
    ],
)
def test_envelope_conflict_guard_reader_defaults_on_with_veto(
    config: object, env_value: str | None, expected: bool, tmp_path: Path
) -> None:
    path = tmp_path / "hub.json"
    if config is not None:
        _ = _write_json(path, config)
    env = {} if env_value is None else {_HUB_GUARD: env_value}
    assert read_envelope_conflict_guard_enabled(env, path) is expected
    assert read_envelope_conflict_guard_enabled({**env, _HUB_ENV: str(path)}) is expected


@pytest.mark.parametrize("guard", [True, False])
def test_claude_p_execution_takes_conflict_guard_from_hub_config(
    guard: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_flag_env(monkeypatch)
    monkeypatch.setenv(_HUB_ENV, str(_write_json(tmp_path / "hub.json", {_HUB_GUARD: guard})))
    monkeypatch.setenv(_AGY_ENV, str(_write_json(tmp_path / "agy.json", {_HUB_GUARD: not guard, _AGY_GUARD: not guard})))
    schema = {"type": "object", "properties": {"name": {"type": "string", "description": "Skill"}}, "required": ["name"]}
    tools = [*_TOOLS, {"type": "function", "function": {"name": "skill_view", "parameters": schema}}]
    calls: list[dict[str, object]] = []
    cb = SimpleNamespace(
        on_text=lambda _t: True, on_reasoning=lambda _r: True,
        on_tool_call=lambda c: calls.append(c) or True, keepalive=None,
    )
    ex = _claude_srv()._Execution(SimpleNamespace(), cb, NormalizerModeSpec(ToolMode.EMULATE), tools)
    assert ex.normalizer._post_call_policy.envelope_conflict_guard_enabled is guard
    ex.normalizer.feed_text('<tool_call>{"name":"skill_view","arguments":{"name":"answer-review-loop"}}</tool_call>')
    ex.normalizer.finish()
    assert [_call_name(c) for c in calls] == ["skill_view"]


@pytest.mark.parametrize("chunks", _CHUNK_SETS, ids=["single", "split_orphan"])
@pytest.mark.parametrize("tail_scan", [False, True])
@pytest.mark.parametrize("contour", ["live_bridge", "agy_tool_turn", "claude_p_execution"])
def test_b05_parity_across_all_three_contours(
    contour: str, tail_scan: bool, chunks: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error_text = ""
    if contour == "live_bridge":
        names, exc = _run_live_bridge(chunks, tail_scan)
    elif contour == "agy_tool_turn":
        names, exc, error_text = _run_agy_turn(chunks, tail_scan, tmp_path, monkeypatch)
    else:
        names, exc = _run_claude_execution(chunks, tail_scan, tmp_path, monkeypatch)

    if not tail_scan:
        assert isinstance(exc, LiveParserError)
        assert "unexpected service tag: tool_call" in str(exc)
        if contour == "agy_tool_turn":
            assert "unexpected service tag: tool_call" in error_text
        assert names == ["read_file"]
        return
    assert exc is None and not error_text
    assert names == ["read_file", "write_file"]
