"""Serialized tool deltas obey the actual wire budget."""

import json
from typing import cast

# These tests exercise the wire FSM clamp directly.
# pyright: reportPrivateUsage=false, reportAny=false

import pytest

from core.sse_tool_delta_split import iter_tool_call_delta_frames
from core.stream_resilience_runtime import (
    EarlyCommitSinkCoordinator,
    StreamResilienceConfig,
    _SseWireFsm,
)
from tests.unit.test_w1_terminal_contract import Sink, always, discard


def arguments_from_frame(frame: str) -> str:
    payload = cast(dict[str, object], json.loads(frame[6:]))
    choices = cast(list[dict[str, object]], payload["choices"])
    delta = cast(dict[str, object], choices[0]["delta"])
    calls = cast(list[dict[str, object]], delta["tool_calls"])
    function = cast(dict[str, str], calls[0]["function"])
    return function["arguments"]


def build_frame(delta: dict[str, object]) -> str:
    return (
        "data: "
        + json.dumps(
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            ensure_ascii=False,
        )
        + "\n\n"
    )


@pytest.mark.parametrize("line,event", [(16384, 65536), (65536, 262144), (1024, 2048)])
@pytest.mark.parametrize("unit", ["x", 'я🙂\n"\\'])
def test_large_roundtrip(monkeypatch: pytest.MonkeyPatch, unit: str, line: int, event: int) -> None:
    monkeypatch.setenv("BRIDGE_SSE_MAX_LINE_BYTES", str(line))
    monkeypatch.setenv("BRIDGE_SSE_MAX_EVENT_BYTES", str(event))
    unit_bytes = len(unit.encode())
    arguments = unit * (262144 // unit_bytes) + "x" * (262144 % unit_bytes)
    assert len(arguments.encode()) == 262144
    calls = [
        {
            "index": 0,
            "id": "call_1",
            "type": "function",
            "function": {"name": "tool", "arguments": arguments},
        }
    ]
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    frames = list(iter_tool_call_delta_frames(calls, build_frame, line, event))
    recovered = ""
    for frame in frames:
        assert len(frame.encode()) <= min(line, event, 16384)
        assert coordinator.emit_chunk(frame.encode())
        recovered += arguments_from_frame(frame)
    assert recovered.encode() == arguments.encode()
    assert coordinator.emit_chunk(b"data: [DONE]\n\n")
    assert not coordinator.cancelled


def test_metadata_overflow() -> None:
    with pytest.raises(ValueError):
        _ = list(
            iter_tool_call_delta_frames(
                [{"id": "x" * 17000, "function": {"name": "t", "arguments": ""}}],
                build_frame,
                16384,
                65536,
            )
        )


@pytest.mark.parametrize("enabled,cap", [("0", 65536), ("1", 262144)])
def test_fallback(monkeypatch: pytest.MonkeyPatch, enabled: str, cap: int) -> None:
    monkeypatch.setenv("BRIDGE_SEMANTIC_TOOL_DELTA", enabled)
    monkeypatch.setenv("BRIDGE_SSE_MAX_EVENT_BYTES", "262144")
    fsm = _SseWireFsm(lambda _: True)
    assert fsm._wire_limit == cap


def test_passthrough_relay_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from types import SimpleNamespace
    from adapters.passthrough_adapter import _SseRelay, PassthroughLimits
    from core.liveness_signals import SseProgress

    monkeypatch.setenv("BRIDGE_SEMANTIC_TOOL_DELTA", "1")
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    arguments = json.dumps({"text": 'я🙂\n"\\' * 30000}, ensure_ascii=False)
    calls = [
        {
            "index": 0,
            "id": "call_1",
            "function": {"name": "tool", "arguments": arguments},
        }
    ]
    source = "".join(iter_tool_call_delta_frames(calls, build_frame, 16384, 65536))
    source += 'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n'
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())

    def write(frame: bytes) -> None:
        assert len(frame) <= 16384
        assert coordinator.emit_chunk(frame)

    relay = _SseRelay(write, None, PassthroughLimits(), {"sanitize": True})
    reader = SimpleNamespace(
        readline=io.BytesIO(source.encode()).readline, progress=SseProgress(None, False)
    )
    try:
        outcome = relay.run(reader)
    finally:
        relay.acc.close()
    assert outcome.done and not outcome.overflow and not outcome.incomplete
    assert not coordinator.cancelled
    recovered = "".join(
        arguments_from_frame(frame.decode())
        for frame in sink.frames
        if b'"tool_calls": [' in frame
    )
    assert recovered.encode() == arguments.encode()
    assert sink.frames[-1] == b"data: [DONE]\n\n"


def test_turn_bytes_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from tests import test_agy_progressive_commit as fixtures
    from agy_runtime.sse_stream_helpers import SseStreamSession
    from agy_runtime.tool_turn_helpers import check_bytes_limit

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    wire: list[str] = []
    logs: list[str] = []
    handler = fixtures._handler(wire, None)
    session = SseStreamSession(handler, {"model": "m"}, (always, logs.append))
    turn = SimpleNamespace(_total_bytes=0, _max_bytes=4, error="")

    def feed(value: str) -> bool:
        return check_bytes_limit(turn, len(value.encode()), logs.append)

    turn.feed = feed
    session.tool_turn = turn
    assert not session._feed_tool_text("12345")
    assert not session.disconnected
    assert session.terminal_reason == "SSE_LIMIT_EXCEEDED"
    assert "event: error" in "".join(wire)
    assert "".join(wire).count("[DONE]") == 1


@pytest.mark.parametrize("enabled,accepted", [("0", False), ("1", True)])
def test_fallback_accepts_actual_event(
    monkeypatch: pytest.MonkeyPatch, enabled: str, accepted: bool
) -> None:
    monkeypatch.setenv("BRIDGE_SEMANTIC_TOOL_DELTA", enabled)
    monkeypatch.setenv("BRIDGE_SSE_MAX_EVENT_BYTES", "262144")
    frames: list[bytes] = []

    def write(frame: bytes) -> bool:
        frames.append(frame)
        return True

    fsm = _SseWireFsm(write)
    event = b":x\n" * 87380 + b":x\n\n"
    assert len(event) == 262144
    assert fsm.feed_wire(event) is accepted
    assert frames == ([event] if accepted else [])


@pytest.mark.parametrize(
    "raw,expected", [("12", 12), ("1048577", 1048576), ("", 262144)]
)
def test_fallback_cap_configuration(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: int
) -> None:
    from core.sse_tool_delta_split import resolve_fallback_wire_cap_bytes

    monkeypatch.setenv("BRIDGE_SSE_FALLBACK_MAX_BYTES", raw)
    assert resolve_fallback_wire_cap_bytes() == expected


@pytest.mark.parametrize("raw", ["0", "-1", "broken"])
def test_invalid_fallback_cap(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    from core.sse_tool_delta_split import resolve_fallback_wire_cap_bytes

    monkeypatch.setenv("BRIDGE_SSE_FALLBACK_MAX_BYTES", raw)
    with pytest.raises(ValueError):
        _ = resolve_fallback_wire_cap_bytes()


def test_passthrough_metadata_limit_is_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from adapters.passthrough_adapter import PassthroughLimits, relay_sse

    monkeypatch.setenv("BRIDGE_SEMANTIC_TOOL_DELTA", "1")
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", "1")
    calls = [
        {"index": 0, "id": "x" * 17000, "function": {"name": "tool", "arguments": "{}"}}
    ]
    source = build_frame({"tool_calls": calls})
    source += 'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n'
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())

    def write(frame: bytes) -> None:
        assert coordinator.emit_chunk(frame)

    outcome = relay_sse(
        io.BytesIO(source.encode()).readline,
        write,
        tool_schemas=None,
        limits=PassthroughLimits(),
    )
    assert outcome.overflow
    assert not coordinator.cancelled
    wire = b"".join(sink.frames)
    assert b"event: error" in wire
    assert b"SSE_LIMIT_EXCEEDED" in wire
    assert wire.count(b"[DONE]") == 1


@pytest.mark.parametrize("function", [None, "invalid", []])
def test_invalid_function(function: object) -> None:
    with pytest.raises(ValueError, match="tool function must be a mapping"):
        _ = list(iter_tool_call_delta_frames([{"function": function}], build_frame, 16384, 65536))


@pytest.mark.parametrize("enabled", ["0", "1"])
@pytest.mark.parametrize(
    "call,reason",
    [
        ({"function": None}, "TOOL_PARSE_ERROR"),
        ({"function": "invalid"}, "TOOL_PARSE_ERROR"),
        ({"function": []}, "TOOL_PARSE_ERROR"),
        ({"function": {"arguments": None}}, "TOOL_PARSE_ERROR"),
        ({"id": "x" * 17000, "function": {"name": "t"}}, "SSE_LIMIT_EXCEEDED"),
    ],
)
def test_on_calls_terminal_error_category(
    monkeypatch: pytest.MonkeyPatch, enabled: str, call: dict[str, object], reason: str
) -> None:
    from tests import test_agy_progressive_commit as fixtures
    from agy_runtime.sse_stream_helpers import SseStreamSession

    monkeypatch.setenv("BRIDGE_SEMANTIC_TOOL_DELTA", "1")
    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", enabled)
    wire: list[str] = []
    session = SseStreamSession(
        fixtures._handler(wire, None), {"model": "m"}, (always, discard)
    )
    if enabled == "0":
        with pytest.raises(ValueError):
            _ = session.on_calls([call])
        assert session.terminal_reason is None
        assert wire == []
    else:
        assert session.on_calls([call]) is False
        assert session.terminal_reason == reason
        assert session.disconnected is False
        assert not session.coordinator.wire_limit_exceeded
        assert reason in "".join(wire)
        assert "".join(wire).count("[DONE]") == 1


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_relay_tool_delta_limit_code(monkeypatch: pytest.MonkeyPatch, enabled: str) -> None:
    from adapters.passthrough_adapter import _SseRelay, _relay_error, PassthroughLimits
    from core.sse_tool_delta_split import ToolDeltaLimitError

    monkeypatch.setenv("BRIDGE_TERMINAL_CONTRACT", enabled)
    frames: list[bytes] = []
    relay = _SseRelay(frames.append, None, PassthroughLimits(), {})
    try:
        assert _relay_error(relay, ToolDeltaLimitError("metadata overflow")).overflow
    finally:
        relay.acc.close()
    error = json.loads(b"".join(frames).split(b"data: ")[1].split(b"\n")[0])["error"]
    assert error["reason_code" if enabled == "1" else "code"] == "SSE_LIMIT_EXCEEDED"
