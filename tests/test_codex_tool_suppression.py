"""Контракты подавления встроенных инструментов Codex без запуска CLI."""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from types import SimpleNamespace
from typing import Protocol, runtime_checkable
from unittest.mock import patch

import pytest

from core.codex_zero_canon_slim import resolve_disabled_features
from core.exec_profile_codex_context import _thread_event, encode_codex_v2_turn, prepare_codex_v2_turn
from core.exec_profile_resident import _resident_context
from core.exec_profile_types import ExecPlan
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident import codex_item_activity as activity
from core.stdio_resident.activity_kinds import useful_activity_kind
from core.stdio_resident.codex_cli_args import build_codex_argv
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import (
    EffectKind, EventKind, ProtocolEvent, ProtocolPhase, ProtocolState, transition,
)
from core.stdio_resident.config import StdioPoolConfig, suppress_builtin_tools_enabled
from core.stdio_resident.runtime_wire import build_turn_deadlines
from core.timeout_ladder import ActivityKind

_SERVER = ExecPlan("ro", "ro", "server", "/tmp", None, "test", None, 1)
_ACTIVE = ProtocolState(phase=ProtocolPhase.TURN_ACTIVE, thread_id="th-private", turn_id="tu-private")
_TOOLS = (
    "commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "collabAgentToolCall",
    "webSearch", "imageView", "sleep", "imageGeneration", "subAgentActivity", "hookPrompt",
)
_MESSAGES = (
    "userMessage", "agentMessage", "functionCallOutput", "plan", "reasoning",
    "enteredReviewMode", "exitedReviewMode", "contextCompaction",
)


@runtime_checkable
class _Suppression(Protocol):
    def build_codex_suppression_config(self) -> dict[str, object]: ...

    def build_codex_turn_options(
        self, base_options: Mapping[str, object], envelope: ResidentTurnEnvelope,
    ) -> Mapping[str, object]: ...


def _suppression() -> _Suppression:
    # Отложенный импорт сохраняет сборку остальных тестов до реализации W1.
    module = import_module("core.stdio_resident.codex_tool_suppression")
    assert isinstance(module, _Suppression)
    return module


def _bind_active_turn(thread_id: str, turn_id: str) -> AbstractContextManager[object]:
    return getattr(activity, "bind_active_turn")(thread_id, turn_id)


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", "/test-private/dynamic_config.json")
    monkeypatch.setattr("core.runtime_env.read_config_snapshot", lambda path: {})
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    monkeypatch.delenv("BRIDGE_CODEX_ZERO_CANON_SLIM_ENABLED", raising=False)
    monkeypatch.delenv("BRIDGE_CODEX_ZERO_CANON_DISABLE_FEATURES", raising=False)


def _envelope(emulate: bool = False, plan: ExecPlan | None = None, profile: str = "standard") -> ResidentTurnEnvelope:
    return ResidentTurnEnvelope(
        identity=ResidentIdentity("owner", "chat", False, "cache", "tu-private", "scope", "", "session"),
        backend_id="codex", model="default", effort="low", cwd_norm="/tmp", secret=b"test-only-secret" * 2,
        emulate_tools=emulate, exec_plan=plan, review_profile=profile, fwd_env={"TOKEN": "env-private"},
    )


def _context(envelope: ResidentTurnEnvelope, **forged: bool) -> dict[str, object]:
    adapter = SimpleNamespace(_protocol="codex-app-server-v2")
    return _resident_context(adapter, {"turn_context": forged}, envelope, "prompt-private")


@pytest.mark.parametrize("emulate", [False, True])
def test_codex_suppression_compat(emulate: bool) -> None:
    envelope = _envelope(emulate)
    assert envelope.slot_profile == "tools-suppressed"
    assert _context(envelope, suppress_builtin_tools=False)["suppress_builtin_tools"] is True
    server = _envelope(emulate, _SERVER)
    assert server.slot_profile.startswith("exec:")
    assert _context(server, suppress_builtin_tools=True)["suppress_builtin_tools"] is False


def test_codex_suppression_trace_receipt() -> None:
    """Образец квитанции W0 из состояния хода, без записи сырого контекста."""
    envelope = _envelope()
    ctx = _context(envelope)
    path = os.environ["BRIDGE_DYNAMIC_CONFIG_PATH"]
    fields = {"config_path_hash": path, "thread_id_hash": _ACTIVE.thread_id, "turn_id_hash": _ACTIVE.turn_id}
    receipt = {
        **{key: sha256(str(value).encode()).hexdigest() for key, value in fields.items()},
        "effective_flags": {"suppression": suppress_builtin_tools_enabled()},
        "mode": "client", "slot_profile": envelope.slot_profile, "suppress_tools": ctx["suppress_builtin_tools"],
        "item_type": "agentMessage", "elapsed_ms": 4, "timeout_phase": "idle", "retry_count": _ACTIVE.retry_errors_seen,
    }
    schema = {
        "config_path_hash": str, "effective_flags": dict, "mode": str, "slot_profile": str,
        "suppress_tools": bool, "thread_id_hash": str, "turn_id_hash": str, "item_type": str,
        "elapsed_ms": int, "timeout_phase": str, "retry_count": int,
    }
    assert {key: type(value) for key, value in receipt.items()} == schema
    flags = receipt["effective_flags"]
    assert isinstance(flags, dict) and set(flags) == {"suppression"} and flags["suppression"] is True
    wire = json.dumps(receipt)
    for raw in (*fields.values(), *envelope.fwd_env.values(), "TOKEN", "test-only-secret", ctx["_full_prompt_fallback"]):
        assert isinstance(raw, str) and raw and raw not in wire


def test_codex_suppression_cli_args() -> None:
    args = ["--disable", "shell_tool", "--disable", "code_mode_host", "--enable", "a", "--enable", "b"]
    assert build_codex_argv(["codex"], {"cli_args": args}) == ["codex", "app-server", *args]


def _args(options: Mapping[str, object]) -> list[str]:
    args = options.get("cli_args", ())
    assert isinstance(args, (list, tuple)) and all(isinstance(arg, str) for arg in args)
    return list(args)


def test_codex_suppression_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _suppression()
    build = module.build_codex_turn_options
    features = resolve_disabled_features({}) + ("code_mode", "code_mode_only", "multi_agent_v2", "standalone_web_search")
    expected = {
        "features": dict.fromkeys(features, False), "agents": {"enabled": False}, "web_search": "disabled",
        "tools": {"update_plan": {"enabled": False}, "experimental_request_user_input": {"enabled": False}},
    }
    assert json.dumps(module.build_codex_suppression_config(), sort_keys=True) == json.dumps(expected, sort_keys=True)
    args = _args(build({}, _envelope()))
    assert args and list(args[::2]) == ["-c"] * len(args[1::2])
    assert tomllib.loads("\n".join(args[1::2])) == expected
    override = build({"suppress_builtin_tools": False}, _envelope())
    assert override["suppress_builtin_tools"] is False and "-c" not in _args(override)
    for envelope in (_envelope(plan=_SERVER), _envelope(profile="zero-canon")):
        assert "-c" not in _args(build({}, envelope))
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "0")
    assert "-c" not in _args(build({}, _envelope(True)))


@pytest.mark.parametrize("mode", ["standard", "emulated", "override", "zero-canon", "server"])
def test_codex_suppression_context_wire(mode: str) -> None:
    zc, server = mode == "zero-canon", mode == "server"
    suppressed = mode in ("standard", "emulated")
    ctx = {
        "zero_canon": zc, "exec_plan": _SERVER if server else None,
        "suppress_builtin_tools": mode != "override", "emulate_tools": mode in ("emulated", "override"),
    }
    event = _thread_event(ctx, zc)
    driver = CodexAppServerV2Driver()
    state, effects = transition(ProtocolState(phase=ProtocolPhase.INITIALIZED), event)
    assert effects[0].payload["method"] == "thread/start"
    thread = effects[0].payload["params"]
    assert isinstance(thread, dict)
    driver._state = replace(state, phase=ProtocolPhase.THREAD_READY, thread_id="th", pending_request_id=None)
    with patch.object(driver, "_apply", wraps=driver._apply) as apply:
        frame = json.loads(encode_codex_v2_turn(driver, "test", ctx))
    assert frame["method"] == "turn/start"
    turn = frame["params"]
    if not zc:
        for start in (event, apply.call_args.args[0]):
            assert start.payload["suppress_tools"] is suppressed
        assert state.suppress_tools is suppressed and driver.protocol_state.suppress_tools is suppressed
    if suppressed:
        assert thread["config"] == _suppression().build_codex_suppression_config()
    else:
        assert "config" not in thread
    if suppressed or zc:
        assert thread["sandbox"] == "read-only" and thread["approvalPolicy"] == "never"
        assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert turn["approvalPolicy"] == "never"


@pytest.mark.parametrize("forged", [True, False])
def test_codex_suppression_untrusted_context(monkeypatch: pytest.MonkeyPatch, forged: bool) -> None:
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "0" if forged else "1")
    ctx = _context(_envelope(), suppress_tools=forged, suppress_builtin_tools=forged)
    assert ctx["suppress_builtin_tools"] is not forged
    assert ctx.get("suppress_tools") is not forged


class _Handle:
    def __init__(self) -> None:
        self.frames: list[dict[str, object]] = []

    def write(self, data: bytes) -> None:
        self.frames.append(json.loads(data))

    def read_stdout_line(self, timeout_s: float) -> SimpleNamespace:
        return SimpleNamespace(line=json.dumps({"id": self.frames[-1]["id"], "result": {"thread": {"id": "new"}}}))


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("current", [False, True])
def test_codex_suppression_warm_policy(previous: bool, current: bool) -> None:
    driver, handle = CodexAppServerV2Driver(), _Handle()
    driver._state = ProtocolState(phase=ProtocolPhase.THREAD_READY, thread_id="old", suppress_tools=previous)
    driver._bind_handle_state(handle, driver._ctx())
    assert prepare_codex_v2_turn(driver, handle, {"suppress_builtin_tools": current}, 1.0)
    changed = previous != current
    assert [frame["method"] for frame in handle.frames] == (["thread/start"] if changed else [])
    assert driver.protocol_state.thread_id == ("new" if changed else "old")
    assert driver.protocol_state.suppress_tools is current


def _item(kind: str, method: str, thread: str = "th-private", turn: str = "tu-private") -> dict[str, object]:
    return {"method": method, "params": {"threadId": thread, "turnId": turn, "item": {"type": kind}}}


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
@pytest.mark.parametrize("kind", _TOOLS + _MESSAGES)
@pytest.mark.parametrize("zc", [False, True])
def test_codex_suppression_client(kind: str, method: str, zc: bool) -> None:
    state = replace(_ACTIVE, suppress_tools=True, zero_canon=zc)
    result, effects = transition(state, ProtocolEvent(EventKind.SERVER_FRAME, _item(kind, method)))
    if kind in _TOOLS:
        code = "zero_canon_tool_event_forbidden" if zc else "builtin_tool_event_forbidden"
        assert result.phase is ProtocolPhase.FAILED and result.error_code == code
        assert effects[0].kind is EffectKind.EMIT_ERROR and effects[0].payload["code"] == code
    else:
        assert result.phase is ProtocolPhase.TURN_ACTIVE and result.error_code is None
        assert any(effect.kind is EffectKind.EMIT_PROGRESS for effect in effects)


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
@pytest.mark.parametrize("kind", _TOOLS)
def test_codex_suppression_server(kind: str, method: str) -> None:
    state = replace(_ACTIVE, exec_plan=_SERVER)
    result, effects = transition(state, ProtocolEvent(EventKind.SERVER_FRAME, _item(kind, method)))
    assert result.phase is ProtocolPhase.TURN_ACTIVE
    assert effects[0].kind is EffectKind.EMIT_DELTA
    assert effects[0].payload["channel"] == "reasoning" and kind in str(effects[0].payload["delta"])


@pytest.mark.parametrize("enabled", [False, True])
def test_codex_suppression_activity(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED", str(int(enabled)))
    limits = {"turn_idle_timeout_s": 5.0, "first_progress_timeout_s": 5.0}
    deadlines = build_turn_deadlines(StdioPoolConfig(), limits, now=0.0, environ={})
    assert deadlines.idle_deadline == 5.0
    method = "item/commandExecution/outputDelta"
    with _bind_active_turn("th-private", "tu-private"):
        assert activity.item_activity_chunk(_item("commandExecution", method, thread="other")) is None
        assert activity.item_activity_chunk(_item("commandExecution", method, turn="other")) is None
        chunk = activity.item_activity_chunk(_item("commandExecution", method))
    if enabled:
        assert chunk is not None and chunk.tool_activity is True
        kind = useful_activity_kind(chunk, False)
        assert kind is ActivityKind.TOOL_CALLS
        deadlines.record_useful(4.0, kind)
        assert deadlines.idle_deadline == 9.0
    else:
        assert chunk is None and deadlines.idle_deadline == 5.0


def test_codex_suppression_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_TOOL_ACTIVITY_ENABLED", "1")
    driver = CodexAppServerV2Driver()
    build = getattr(driver, "build_turn_options", None)
    assert callable(build) and "-c" in _args(build({}, _envelope()))
    driver._state = _ACTIVE
    method = "item/commandExecution/outputDelta"
    own = _item("commandExecution", method)
    other = _item("commandExecution", method, turn="other")
    before = activity.item_activity_chunk(own)
    with _bind_active_turn("th-private", "other"):
        assert activity.item_activity_chunk(own) is None
        with pytest.raises(RuntimeError, match="test"):
            with _bind_active_turn("th-private", "tu-private"):
                assert activity.item_activity_chunk(own) is not None
                raise RuntimeError("test")
        assert activity.item_activity_chunk(own) is None
        assert driver.decode_line(json.dumps(other)) is None
        chunk = driver.decode_line(json.dumps(own))
        assert chunk is not None and chunk.tool_activity is True
        assert activity.item_activity_chunk(own) is None
        assert activity.item_activity_chunk(other) is not None
    assert activity.item_activity_chunk(own) == before
