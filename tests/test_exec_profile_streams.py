"""Потоковые контракты native execution и побайтная совместимость Standard."""

from __future__ import annotations

# pyright: reportAny=false, reportPrivateUsage=false

import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from adapters.stdio_resident_delta import stream_assembled_deltas
from core.exec_profile_capabilities import lookup_backend_capabilities
from core.exec_profile_types import ExecPlan
from core.resident_identity import ResidentIdentity
from core.resident_turn_envelope import ResidentTurnEnvelope
from core.stdio_resident import runtime_wire
from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import ProtocolPhase, ProtocolState
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_poll_slice import PollSliceOptions
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime
from core.stdio_resident.runtime_types import (
    ResidentTurnOptions, ResourceLimitError, _TurnState,
)
from core.stdio_resident.turn_deadlines import TurnTimeoutError, _TurnDeadlines


def _plan(protocol: str) -> ExecPlan:
    return ExecPlan(
        "coder", "coder", "server", "/project",
        lookup_backend_capabilities("stdio_resident", protocol), "scope", "grant", 1,
    )


def _native_chunks(protocol: str) -> list[DecodedChunk]:
    if protocol == "codex-app-server-v2":
        driver = CodexAppServerV2Driver()
        driver._state = ProtocolState(
            phase=ProtocolPhase.TURN_ACTIVE, thread_id="t", turn_id="u",
            suppress_tools=True, exec_plan=_plan(protocol),
        )
        frames = [
            {"method": "item/started", "params": {"threadId": "t", "turnId": "u", "item": {"type": "commandExecution"}}},
            {"method": "item/commandExecution/outputDelta", "params": {"threadId": "t", "turnId": "u", "delta": "SECRET"}},
            {"method": "item/agentMessage/delta", "params": {"threadId": "t", "turnId": "u", "delta": "done"}},
            {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "u", "status": "completed"}}},
        ]
    else:
        driver = ClaudeStreamJsonDriver()
        assert driver.prepare_turn(None, {"exec_plan": _plan(protocol)})
        frames = [
            {"type": "stream_event", "event": {"type": "content_block_start",
             "content_block": {"type": "tool_use", "id": "call", "name": "Bash",
                               "input": {"command": "SECRET"}}}},
            {"type": "result", "result": "done"},
        ]
    chunks = [driver.decode_line(json.dumps(frame)) for frame in frames]
    assert all(chunk is not None for chunk in chunks)
    return [chunk for chunk in chunks if chunk is not None]


@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "claude-stream-json"])
def test_native_cycle_formats_reasoning_then_terminal_content(protocol: str) -> None:
    chunks = _native_chunks(protocol)
    frames = list(stream_assembled_deltas(iter(chunks), usage_enabled=False))
    choices = [frame["choices"][0] for frame in frames]
    assert choices[0]["delta"].get("reasoning_content")
    assert not choices[0]["delta"].get("content")
    assert all("tool_calls" not in choice["delta"] for choice in choices)
    assert all(choice["finish_reason"] is None for choice in choices[:-1])
    assert choices[-1]["finish_reason"] == "stop"
    assert "".join(choice["delta"].get("content", "") for choice in choices) == "done"
    assert "SECRET" not in json.dumps(frames)


def _sse(chunks: Iterator[DecodedChunk]) -> bytes:
    return b"".join(
        b"data: " + json.dumps(frame, separators=(",", ":")).encode() + b"\n\n"
        for frame in stream_assembled_deltas(chunks, usage_enabled=False)
    )


def test_off_client_tool_sse_matches_frozen_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    driver = ClaudeStreamJsonDriver()
    native = driver.decode_line(json.dumps({"type": "stream_event", "event": {
        "type": "content_block_start", "content_block": {
            "type": "tool_use", "id": "call-fixed", "name": "Read", "input": {},
        },
    }}))
    assert native is not None
    wire = _sse(iter([native, DecodedChunk(is_terminal=True, is_tool_stop=True)]))
    assert wire == (
        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"type":"tool_use",'
        b'"id":"call-fixed","name":"Read","input":{}}]},'
        b'"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
    )


def test_off_mcp_capture_keeps_frozen_client_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    envelope = SimpleNamespace(exec_plan=None, emulate_tools=True, tool_choice=None,
                               tool_schemas={"read": {"parameters": {"type": "object"}}})
    config = StdioPoolConfig(mcp_tool_capture_enabled=True, suppress_builtin_tools_enabled=True)
    server, session, spec = runtime_wire._build_turn_mcp_context(envelope, {"mcp_config": config})
    assert server is not None and session is not None and spec is not None
    response = session.handle_rpc_request({"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "mcp__bridge__read", "arguments": {}}})
    assert response.captured_tool_call
    chunk = runtime_wire._finish_mcp_capture(Mock(), Mock(), {}, server, cancel=False)
    assert _sse(iter([chunk])) == (
        b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
        b'"id":"call_mcp_0","type":"function","function":{"name":"read",'
        b'"arguments":"{}"}}]},"finish_reason":"tool_calls"}]}\n\n'
    )
    envelope.exec_plan = _plan("codex-app-server-v2")
    assert runtime_wire._build_turn_mcp_context(envelope, {"mcp_config": config}) == (None, None, None)


def test_off_affinity_matches_frozen_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_EXEC_PROFILES_ENABLED", "0")
    monkeypatch.setenv("BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED", "1")
    identity = ResidentIdentity(
        principal_hash="p", conversation_id="chat", ephemeral=False, cache_key="cache",
        turn_id="turn", scope="scope", subagent_id="", scoped_session_id="session",
    )
    envelope = ResidentTurnEnvelope(
        identity=identity, backend_id="backend", model="model", effort="medium",
        cwd_norm="/project", secret=b"s" * 32, emulate_tools=True,
    )
    key = envelope.affinity_key()
    assert envelope.exec_plan is None and envelope.identity is identity
    assert envelope.slot_profile == "tools-suppressed"
    assert (key.owner_hash, key.chat_key, key.backend_id, key.model, key.effort,
            key.cwd_norm, key.review_profile, key.slot_profile) == (
        "p", "session", "backend", "model", "medium", "/project", "standard", "tools-suppressed",
    )
    assert key.env_digest == "8abb13228c2e35aae1a78b88a1b08524"


def _runtime_state(cap: int) -> tuple[ResidentBridgeRuntime, _TurnState, Mock]:
    pool = Mock()
    runtime = ResidentBridgeRuntime(pool, Mock(), StdioPoolConfig())
    slot = SimpleNamespace(slot_id="slot", lease_id="lease", handle=Mock(generation=1))
    state = _TurnState(
        SimpleNamespace(exec_plan=_plan("codex-app-server-v2")),
        ResidentTurnOptions(argv_builder=lambda: [], max_output_bytes=cap),
        "session", slot, SimpleNamespace(), True, dispatched=True,
    )
    return runtime, state, pool


@pytest.mark.parametrize("cap", [4, 5])
def test_native_cap_counts_combined_utf8_output(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    runtime, state, pool = _runtime_state(cap)
    chunks = [DecodedChunk(reasoning="я"), DecodedChunk(text="答"), DecodedChunk(reasoning="!")]
    monkeypatch.setattr(runtime, "_driver_chunks", Mock(return_value=iter(chunks)))
    stream = runtime._stream_and_commit_turn(state)
    assert next(stream).reasoning == "я"
    if cap == 5:
        assert next(stream).text == "答"
    with pytest.raises(ResourceLimitError, match="^output_limit_exceeded$"):
        _ = next(stream)
    pool.release.assert_called_once_with("slot", cancel=True, lease_id="lease")
    pool.close_if_idle.assert_called_once_with("slot", 1)


def test_native_reasoning_slides_idle_but_empty_keepalive_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deadlines = _TurnDeadlines(5, 100, 5, 5)
    now = [4.0]
    progress = _native_chunks("claude-stream-json")[0]
    driver = SimpleNamespace(decode_line=Mock(return_value=progress), is_terminal=Mock(return_value=False))
    handle = SimpleNamespace(write=Mock())
    monkeypatch.setattr(runtime_wire, "read_next_with_poll_slice", Mock(return_value=("line", "native")))
    opts = PollSliceOptions(now_fn=lambda: now[0])
    chunk, _, _ = runtime_wire._read_decoded_step(driver, handle, deadlines, {}, opts)
    assert chunk is progress and deadlines.idle_deadline == 9
    now[0] = 8
    _ = runtime_wire._read_decoded_step(driver, handle, deadlines, {}, opts)
    assert deadlines.idle_deadline == 13
    driver.decode_line = Mock(return_value=DecodedChunk())
    now[0] = 12
    _ = runtime_wire._read_decoded_step(driver, handle, deadlines, {}, opts)
    assert deadlines.idle_deadline == 13
    keepalive = Mock(return_value=True)
    runtime_wire._mcp_timeout_tick(deadlines, 8, PollSliceOptions(
        now_fn=lambda: now[0], keepalive=keepalive, last_ka_ref=[0],
    ))
    assert deadlines.idle_deadline == 13
    with pytest.raises(TurnTimeoutError, match="idle_timeout"):
        _ = deadlines.next_timeout(13)
