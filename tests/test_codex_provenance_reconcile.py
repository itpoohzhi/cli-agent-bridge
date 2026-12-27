from __future__ import annotations

import gc
import time
import tracemalloc
from collections.abc import Mapping
from dataclasses import replace
from math import ceil
from statistics import median
from typing import cast

import pytest

from adapters.stdio_resident_delta import stream_assembled_deltas
from core.stdio_resident.codex_protocol_fsm import (
    EffectKind,
    EventKind,
    ProtocolEvent,
    ProtocolPhase,
    ProtocolState,
    transition,
)
from core.stdio_resident.codex_tool_suppression import (
    build_codex_suppression_cli_args,
    build_codex_suppression_config,
)
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk
from core.stdio_resident.sampling_guard import SecurityPostureViolation, validate_suppressed_posture
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer, ToolPassLedger
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.stdio_resident.turn_stream import TurnStreamAssembler

_THREAD = "thr_1"
_TURN = "turn_1"
_READ = '<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>'
_PAIR = _READ + '<tool_call>{"name": "terminal", "arguments": {"cmd": "ls"}}</tool_call>'
_LEGACY_EXCLUDED_FEATURES = (
    "unified_exec_tty", "write_stdin_approval", "exec_permission_approvals",
)
_DISABLED_FEATURES = ("unified_exec", "code_mode", "code_mode_host", *_LEGACY_EXCLUDED_FEATURES)
_ProfileFrame = tuple[str, str, bool]


def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


def _frame(method: str, **params: object) -> dict[str, object]:
    return {"method": method, "params": {"threadId": _THREAD, "turnId": _TURN, **params}}


def _content(item_id: str, text: str) -> dict[str, object]:
    return _frame("item/agentMessage/delta", itemId=item_id, delta=text)


def _completed(item_id: str) -> dict[str, object]:
    return _frame("item/completed", item={"id": item_id, "type": "agentMessage", "text": ""})


def _usage() -> dict[str, object]:
    tokens = {"inputTokens": 40, "outputTokens": 15, "totalTokens": 55}
    return _frame("thread/tokenUsage/updated", tokenUsage={"last": tokens, "total": tokens})


def _replay_frames() -> tuple[dict[str, object], ...]:
    return (
        _content("msg_0", _PAIR), _completed("msg_0"), _usage(),
        _content("msg_1", _PAIR), _completed("msg_1"),
    )


def _active_state(*, suppress_tools: bool = True) -> ProtocolState:
    return ProtocolState(
        phase=ProtocolPhase.TURN_ACTIVE, epoch=1, next_request_id=5,
        thread_id=_THREAD, turn_id=_TURN, suppress_tools=suppress_tools, zero_canon=False,
    )


def _codex_chunks(frames: tuple[dict[str, object], ...]):
    state = _active_state()
    for frame in frames:
        state, effects = transition(state, ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=frame))
        chunk = codex_v2_effects_to_chunk(effects, frame)
        assert chunk is not None, frame["method"]
        yield chunk


def _discard_sse(_kind: str, _payload: object) -> bool:
    return True


def _bridge(config: BridgeTurnConfig) -> LiveToolStreamBridge:
    return LiveToolStreamBridge(emulate_tools=True, sse_writer=_discard_sse, config=config)


def _drive(bridge: LiveToolStreamBridge, frames: tuple[dict[str, object], ...]):
    chunks = tuple(_codex_chunks(frames))
    for delta in stream_assembled_deltas(chunks, bridge=bridge):
        assert "_bridge_provenance" not in delta
        choice_delta = _mapping(_mapping(cast("list[object]", delta["choices"])[0])["delta"])
        assert "_bridge_provenance" not in choice_delta
        content = choice_delta.get("content")
        if content:
            assert isinstance(content, str)
            bridge.on_sse_event("content", content)
    return chunks


def test_wired_suppressed_replay_reconciles_at_usage_boundary() -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active"))
    first, completed, usage, _, _ = _drive(bridge, _replay_frames())
    assert _mapping(first.raw.get("_bridge_provenance")).get("item_id") == "msg_0"
    assert _mapping(completed.raw.get("_bridge_provenance")).get("pass_boundary", False) is False
    provenance = _mapping(usage.raw.get("_bridge_provenance"))
    assert provenance.get("pass_boundary") is True
    assert provenance.get("suppressed_turn") is True

    assembler = TurnStreamAssembler()
    assembler.process_chunk(first)
    assert assembler.process_chunk(completed).pass_boundary is False
    boundary = assembler.process_chunk(usage)
    assert boundary.pass_boundary is True
    assert boundary.suppressed_turn is True

    result = bridge.finalize()
    assert tuple(call.function.name for call in result.tool_calls) == ("read_file", "terminal")
    snapshot = bridge.last_snapshot()
    assert snapshot is not None
    assert snapshot.pass_boundaries == (True,)
    assert bridge.finalize() is result


def test_usage_after_reasoning_summary_but_before_content_is_not_a_boundary() -> None:
    reasoning = _frame(
        "item/reasoning/summaryTextDelta", itemId="reason_0", summaryIndex=0, delta="thinking",
    )
    state, effects = transition(
        _active_state(), ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=reasoning),
    )
    assert any(effect.kind is EffectKind.EMIT_DELTA for effect in effects)
    assert state.saw_content_delta is False
    usage = _usage()
    _, effects = transition(state, ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=usage))
    chunk = codex_v2_effects_to_chunk(effects, usage)
    assert chunk is not None
    assert _mapping(chunk.raw.get("_bridge_provenance", {})).get("pass_boundary", False) is False
    assert TurnStreamAssembler().process_chunk(chunk).pass_boundary is False


@pytest.mark.parametrize(
    ("left", "right", "expected_names"),
    (
        (_READ, _READ, ("read_file", "read_file")),
        ('<tool_call>{"name": "read_file",', ' "arguments": {"path": "x.py"}}</tool_call>', ()),
    ),
    ids=("legitimate-AA", "split-XML"),
)
def test_item_completion_closes_item_without_creating_a_pass(
    left: str, right: str, expected_names: tuple[str, ...],
) -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active", max_open_items=1))
    first, completed, _, _ = _drive(
        bridge,
        (_content("msg_0", left), _completed("msg_0"), _content("msg_1", right), _completed("msg_1")),
    )
    provenance = _mapping(completed.raw.get("_bridge_provenance"))
    assert provenance.get("item_id") == "msg_0"
    assert provenance.get("item_completed") is True
    assert provenance.get("pass_boundary", False) is False
    assembler = TurnStreamAssembler()
    assembler.process_chunk(first)
    done = assembler.process_chunk(completed)
    assert done.item_id == "msg_0"
    assert done.item_completed is True
    assert done.pass_boundary is False

    assert tuple(call.function.name for call in bridge.finalize().tool_calls) == expected_names
    snapshot = bridge.last_snapshot()
    assert snapshot is not None
    assert snapshot.pass_boundaries == ()


@pytest.mark.parametrize(
    ("method", "item_type"),
    (
        ("item/started", "custom_tool_call"),
        ("item/started", "commandExecution"),
        ("codex/event/exec_command_begin", None),
        ("item/completed", "mcpToolCall"),
    ),
)
def test_native_tool_events_fail_closed_only_on_suppressed_turns(
    method: str, item_type: str | None,
) -> None:
    frame = _frame(method) if item_type is None else _frame(
        method, item={"id": "native_0", "type": item_type},
    )
    event = ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=frame)
    _, blocked = transition(_active_state(), event)
    blocked_ok = any(
        (
            effect.kind is EffectKind.EMIT_PROGRESS
            and _mapping(effect.payload).get("blocked_native_tool") is True
            and _mapping(effect.payload).get("blocked_method") == method
        )
        or (
            effect.kind is EffectKind.EMIT_ERROR
            and _mapping(effect.payload).get("code") == "builtin_tool_event_forbidden"
        )
        for effect in blocked
    )
    assert blocked_ok
    assert not any(effect.kind is EffectKind.EMIT_DELTA for effect in blocked)

    _, allowed = transition(_active_state(suppress_tools=False), event)
    assert all(
        not isinstance(effect.payload, Mapping) or "blocked_native_tool" not in _mapping(effect.payload)
        for effect in allowed
    )


def test_shadow_returns_legacy_calls_and_records_mismatch() -> None:
    legacy_bridge = _bridge(BridgeTurnConfig(mode="legacy"))
    _drive(legacy_bridge, _replay_frames())
    legacy_result = legacy_bridge.finalize()

    bridge = _bridge(BridgeTurnConfig(mode="shadow"))
    _drive(bridge, _replay_frames())
    result = bridge.finalize()

    assert len(result.tool_calls) == 4
    assert tuple((c.function.name, c.function.arguments) for c in result.tool_calls) == tuple(
        (c.function.name, c.function.arguments) for c in legacy_result.tool_calls
    )
    assert result.text == legacy_result.text == ""
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.shadow_mismatch is True
    assert legacy_bridge.last_snapshot() is None
    assert bridge.finalize() is result


def test_text_only_finalize_is_idempotent_and_publishes_snapshot() -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active"))
    _drive(bridge, (_content("msg_0", "hello"), _completed("msg_0")))
    result = bridge.finalize()
    assert result.text == "hello"
    assert not result.tool_calls
    assert bridge.finalize() is result
    assert bridge.last_snapshot() is not None


def test_cancel_uses_strict_epoch_pinned_by_start_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "true")
    start = ProtocolEvent(
        kind=EventKind.START_TURN,
        payload={"threadId": _THREAD, "input": [{"type": "text", "text": "hello"}]},
    )
    for phase in ProtocolPhase:
        idle = ProtocolState(phase=phase, thread_id=_THREAD, strict_epoch=False)
        started, effects = transition(idle, start)
        if any(
            effect.kind is EffectKind.SEND_FRAME and _mapping(effect.payload).get("method") == "turn/start"
            for effect in effects
        ):
            break
    else:
        pytest.fail("START_TURN did not send turn/start")
    assert started.strict_epoch is True
    active = replace(started, phase=ProtocolPhase.TURN_ACTIVE, turn_id=_TURN)
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "false")
    cancel = ProtocolEvent(kind=EventKind.CANCEL_TURN)
    cancelled, first = transition(active, cancel)
    _, second = transition(cancelled, cancel)
    assert [
        _mapping(effect.payload).get("method")
        for effect in first if effect.kind is EffectKind.SEND_FRAME
    ] == ["turn/interrupt"]
    assert not any(effect.kind is EffectKind.SEND_FRAME for effect in second)


def test_sampling_guard_security_posture() -> None:
    validate_suppressed_posture(suppress_tools=True, sandbox_policy="read-only", approval_policy="never")
    for sandbox, approval in (
        ("readOnly", "never"), ("danger-full-access", "never"), ("read-only", "on-request"),
    ):
        with pytest.raises(SecurityPostureViolation):
            validate_suppressed_posture(suppress_tools=True, sandbox_policy=sandbox, approval_policy=approval)


def test_codex_suppression_features_and_legacy_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY", raising=False)
    features = _mapping(build_codex_suppression_config().get("features"))
    cli_args = build_codex_suppression_cli_args()
    for name in _DISABLED_FEATURES:
        assert features.get(name) is False
        assert any(f"features.{name}=false" in arg for arg in cli_args)
    legacy = build_codex_suppression_config(env={"BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY": "legacy"})
    legacy_features = _mapping(legacy.get("features"))
    assert all(name not in legacy_features for name in _LEGACY_EXCLUDED_FEATURES)


def _profile_turn(frames: tuple[_ProfileFrame, ...]) -> tuple[ItemXmlFramer, ToolPassLedger]:
    framer, ledger = ItemXmlFramer(max_item_bytes=131072), ToolPassLedger()
    ledger.start(1)
    seq = 0
    for item_id, text, close_after in frames:
        for call in framer.feed(item_id, text):
            seq += 1
            assert ledger.record_call(1, item_id, seq, call) is True
        if close_after:
            framer.close_item(item_id)
    return framer, ledger


def _profile_batch_ns(frames: tuple[_ProfileFrame, ...], turns: int) -> int:
    start = time.perf_counter_ns()
    for _ in range(turns):
        _profile_turn(frames)
    return time.perf_counter_ns() - start


def test_marginal_core_memory_and_worst_case_cpu() -> None:
    frames = (
        ("msg_pad", "p" * 98_304, True),
        *(("msg_work", f"delta-{i:02d} ", i == 66) for i in range(67)),
        ("msg_call", _READ, True), ("msg_end", "done", True),
    )
    samples = 128
    gc.collect()
    tracemalloc.start()
    try:
        base_bytes, _ = tracemalloc.get_traced_memory()
        live_turns = [_profile_turn(frames) for _ in range(samples)]
        live_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    live_turns.clear()
    assert (live_bytes - base_bytes) / samples <= 150 * 1024

    _profile_turn(frames)
    timings = sorted(_profile_batch_ns(frames, 1) for _ in range(samples))
    assert timings[ceil(0.95 * samples) - 1] <= 12_000_000
    ratios: list[float] = []
    for _ in range(5):
        small = _profile_batch_ns(frames, 32)
        ratios.append(_profile_batch_ns(frames, 64) / max(small, 1))
    assert median(ratios) <= 2.20
