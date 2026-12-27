from __future__ import annotations

import gc
import math
import time
import tracemalloc

import pytest

from core.stdio_resident.codex_protocol_fsm import (
    EffectKind, EventKind, ProtocolEvent, ProtocolPhase, ProtocolState, transition,
)
from core.stdio_resident.codex_tool_suppression import (
    build_codex_suppression_cli_args, build_codex_suppression_config,
)
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk
from core.stdio_resident.sampling_guard import (
    SecurityPostureViolation, is_forbidden_native_tool_event, validate_suppressed_posture,
)
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer, ToolPassLedger
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge, TurnUsage
from core.stdio_resident.turn_stream import TurnStreamAssembler

_DISABLED_FEATURES = (
    "unified_exec", "unified_exec_tty", "write_stdin_approval",
    "exec_permission_approvals", "code_mode", "code_mode_host",
)
_LEGACY_EXCLUDED_FEATURES = (
    "unified_exec_tty", "write_stdin_approval", "exec_permission_approvals",
)


def _xml_call(name: str, path: str) -> str:
    return f'<tool_call><name>{name}</name><arguments>{{"path":"{path}"}}</arguments></tool_call>'


def _feed_messages(messages: tuple[tuple[str, str], ...], *, suppressed: bool) -> tuple[str, ...]:
    framer = ItemXmlFramer(max_item_bytes=131072)
    ledger = ToolPassLedger(BridgeTurnConfig(mode="active"))
    ledger.start(1)
    for idx, (item_id, text) in enumerate(messages):
        if idx > 0:
            ledger.mark_pass_boundary(suppressed=suppressed)
        calls = framer.feed(item_id, text)
        for seq, call in enumerate(calls):
            ledger.record_call(1, item_id, seq, call)
        framer.close_item(item_id)
    return tuple(c.name for c in ledger.commit_snapshot("seed").calls)


def _build_turn_frames(padding: str, tool_xml: str) -> tuple[tuple[str, str, bool], ...]:
    items: list[tuple[str, str, bool]] = [("msg_pad", padding, True)]
    for i in range(67):
        items.append(("msg_work", f"delta-{i:02d} ", i == 66))
    items.append(("msg_call", tool_xml, True))
    items.append(("msg_end", "done", True))
    return tuple(items)


def _run_turn_frames(frames: tuple[tuple[str, str, bool], ...]) -> tuple[ItemXmlFramer, ToolPassLedger]:
    framer = ItemXmlFramer(max_item_bytes=131072)
    ledger = ToolPassLedger(BridgeTurnConfig(mode="active"))
    ledger.start(1)
    seq_by_item: dict[str, int] = {}
    for item_id, text, close_after in frames:
        for call in framer.feed(item_id, text):
            seq = seq_by_item.get(item_id, 0)
            ledger.record_call(1, item_id, seq, call)
            seq_by_item[item_id] = seq + 1
        if close_after:
            framer.close_item(item_id)
    return framer, ledger


def _time_turns_ns(frames: tuple[tuple[str, str, bool], ...], count: int) -> int:
    start_ns = time.perf_counter_ns()
    for _ in range(count):
        _ = _run_turn_frames(frames)
    return time.perf_counter_ns() - start_ns


def _measure_doubling_median(frames: tuple[tuple[str, str, bool], ...], base_turns: int) -> float:
    _ = _time_turns_ns(frames, base_turns)
    _ = _time_turns_ns(frames, base_turns * 2)
    ratios: list[float] = []
    for _ in range(5):
        gc.disable()
        try:
            t_small = _time_turns_ns(frames, base_turns)
            t_double = _time_turns_ns(frames, base_turns * 2)
        finally:
            gc.enable()
        ratios.append(t_double / max(t_small, 1))
    ratios.sort()
    return ratios[2]


def test_end_to_end_fsm_usage_stream_pass_boundary_and_cancel() -> None:
    state = ProtocolState(
        phase=ProtocolPhase.TURN_ACTIVE, epoch=1, next_request_id=5,
        thread_id="thr_1", turn_id="turn_1", suppress_tools=True,
    )
    usage_frame: dict[str, object] = {
        "method": "thread/tokenUsage/updated",
        "params": {
            "threadId": "thr_1", "turnId": "turn_1",
            "tokenUsage": {
                "last": {"inputTokens": 40, "outputTokens": 15, "totalTokens": 55},
                "total": {"inputTokens": 40, "outputTokens": 15, "totalTokens": 55},
            },
        },
    }
    delta_frame: dict[str, object] = {
        "method": "item/agentMessage/delta",
        "params": {"threadId": "thr_1", "turnId": "turn_1", "itemId": "msg_1", "delta": "hi"},
    }
    state_1, item_effects = transition(state, ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=delta_frame))
    state_2, usage_effects = transition(state_1, ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=usage_frame))
    item_chunk = codex_v2_effects_to_chunk(item_effects, delta_frame)
    usage_chunk = codex_v2_effects_to_chunk(usage_effects, usage_frame)
    assert item_chunk is not None and usage_chunk is not None
    item_prov = item_chunk.raw.get("_bridge_provenance")
    usage_prov = usage_chunk.raw.get("_bridge_provenance")
    assert isinstance(item_prov, dict) and item_prov.get("item_id") == "msg_1"
    assert isinstance(usage_prov, dict) and usage_prov.get("pass_boundary") is True
    assert usage_prov.get("suppressed_turn") is True
    assembler = TurnStreamAssembler()
    _ = assembler.process_chunk(item_chunk)
    assert assembler.process_chunk(usage_chunk).pass_boundary is True
    state_c1, cancel_1 = transition(state_2, ProtocolEvent(kind=EventKind.CANCEL_TURN))
    _, cancel_2 = transition(state_c1, ProtocolEvent(kind=EventKind.CANCEL_TURN))
    interrupts = [
        eff for eff in (*cancel_1, *cancel_2)
        if eff.kind is EffectKind.SEND_FRAME
        and isinstance(eff.payload, dict)
        and eff.payload.get("method") == "turn/interrupt"
    ]
    assert len(interrupts) == 1


def test_codex_tool_suppression_disables_unified_exec_and_code_mode_host() -> None:
    config = build_codex_suppression_config()
    features = config.get("features")
    assert isinstance(features, dict)
    cli_args = build_codex_suppression_cli_args()
    for name in _DISABLED_FEATURES:
        assert features.get(name) is False
        assert any(f"features.{name}=false" in arg for arg in cli_args)
    legacy_config = build_codex_suppression_config(env={"BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY": "legacy"})
    legacy_features = legacy_config.get("features")
    assert isinstance(legacy_features, dict)
    for name in _LEGACY_EXCLUDED_FEATURES:
        assert name not in legacy_features


def test_live_sqlite_rows_reconciled_and_ab_ab_preserved() -> None:
    call_a = _xml_call("read_file", "a.py")
    call_b = _xml_call("grep_search", "b.py")
    pair = call_a + call_b
    assert len(_feed_messages((("msg_0", pair), ("msg_1", pair)), suppressed=True)) == 2
    assert len(_feed_messages((("msg_0", pair), ("msg_1", pair)), suppressed=False)) == 4
    ab_to_a = _feed_messages((("msg_0", pair), ("msg_1", call_a)), suppressed=True)
    assert len(ab_to_a) == 2 and set(ab_to_a) == {"read_file", "grep_search"}
    split_msgs = (
        ("item_a", "<tool_call><name>read_file</name>"),
        ("item_b", '<arguments>{"path":"split.py"}</arguments></tool_call>'),
    )
    assert len(_feed_messages(split_msgs, suppressed=True)) == 0


def test_turn_outcome_bridge_mode_pinning_and_legacy_killswitch(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted: list[tuple[str, object]] = []

    def _writer(kind: str, payload: object) -> bool:
        emitted.append((kind, payload))
        return True

    json_a = '<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>'
    json_b = '<tool_call>{"name": "read_file", "arguments": {"path": "b.py"}}</tool_call>'
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "active")
    bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=_writer)
    assert bridge.turn_ledger_mode() == "active"
    bridge.on_sse_event("content", json_a)
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "legacy")
    assert bridge.turn_ledger_mode() == "active"
    result = bridge.finalize(usage=TurnUsage(prompt_tokens=40, completion_tokens=15))
    assert len(result.tool_calls) == 1
    first_call = result.tool_calls[0]
    assert first_call.id.startswith("call_") and first_call.function.name == "read_file"
    next_bridge = LiveToolStreamBridge(emulate_tools=True, sse_writer=_writer)
    assert next_bridge.turn_ledger_mode() == "legacy"
    next_bridge.on_sse_event("content", json_b)
    assert len(next_bridge.finalize(usage=TurnUsage(prompt_tokens=20, completion_tokens=5)).tool_calls) == 1


def test_marginal_core_memory_and_worst_case_cpu() -> None:
    frames = _build_turn_frames("p" * 98_304, _xml_call("read_file", "a.py"))
    open_turns: list[tuple[ItemXmlFramer, ToolPassLedger] | None] = [None] * 760
    gc.collect()
    tracemalloc.start()
    try:
        base_bytes, _ = tracemalloc.get_traced_memory()
        for idx in range(760):
            open_turns[idx] = _run_turn_frames(frames)
        live_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    open_turns.clear()
    marginal_kib_per_turn = (live_bytes - base_bytes) / 1024.0 / 760.0
    assert marginal_kib_per_turn <= 150.0
    _ = _run_turn_frames(frames)
    turn_ms: list[float] = []
    for _ in range(760):
        t0 = time.perf_counter_ns()
        _ = _run_turn_frames(frames)
        turn_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
    turn_ms.sort()
    p95_cpu_ms = turn_ms[math.ceil(0.95 * len(turn_ms)) - 1]
    assert p95_cpu_ms <= 12.0
    assert _measure_doubling_median(frames, base_turns=32) <= 2.20


def test_sampling_guard_security_posture_and_forbidden_native_exec() -> None:
    with pytest.raises(SecurityPostureViolation):
        validate_suppressed_posture(suppress_tools=True, sandbox_policy="danger-full-access", approval_policy="never")
    with pytest.raises(SecurityPostureViolation):
        validate_suppressed_posture(suppress_tools=True, sandbox_policy="read-only", approval_policy="on-request")
    assert is_forbidden_native_tool_event(
        "item/started", {"item": {"type": "custom_tool_call"}}, suppress_tools=True
    ) is True
    assert is_forbidden_native_tool_event(
        "item/started", {"item": {"type": "commandExecution"}}, suppress_tools=True
    ) is True
    assert is_forbidden_native_tool_event(
        "item/started", {"item": {"type": "custom_tool_call"}}, suppress_tools=False
    ) is False
