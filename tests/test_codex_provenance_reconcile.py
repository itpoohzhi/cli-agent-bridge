from __future__ import annotations

import gc
import time
import tracemalloc
from collections.abc import Iterable, Mapping
from dataclasses import replace
from math import ceil
from statistics import median
from types import SimpleNamespace
from typing import cast

import pytest

from adapters import stdio_resident_delta
from adapters.stdio_resident_delta import execute_stdio_turn, stream_assembled_deltas
from core.backend_adapter import TurnContext
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import codex_tool_suppression as suppression
from core.stdio_resident.codex_protocol_fsm import EffectKind, EventKind
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk
from core.stdio_resident.sampling_guard import SecurityPostureViolation, validate_suppressed_posture
from core.stdio_resident.tool_pass import BridgeTurnConfig, ItemXmlFramer, ToolPassLedger
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.stdio_resident.turn_stream import TurnStreamAssembler

_THREAD, _TURN = "thr_1", "turn_1"
_READ = '<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>'
_PAIR = _READ + '<tool_call>{"name": "terminal", "arguments": {"cmd": "ls"}}</tool_call>'
_HEAD, _TAIL = '{"name": "read_file",', ' "arguments": {"path": "x.py"}}</tool_call>'
_INVOKE = '<invoke name="bash"><parameter name="command">ls</parameter></invoke>'
_LEGACY_EXCLUDED_FEATURES = ("unified_exec_tty", "write_stdin_approval", "exec_permission_approvals")
_DISABLED_FEATURES = ("unified_exec", "code_mode", "code_mode_host", *_LEGACY_EXCLUDED_FEATURES)
_NATIVE_ERROR = "builtin_tool_event_forbidden"

def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)

def _frame(method: str, **params: object) -> dict[str, object]:
    return {"method": method, "params": {"threadId": _THREAD, "turnId": _TURN, **params}}

def _content(item_id: str, text: str) -> dict[str, object]:
    return _frame("item/agentMessage/delta", itemId=item_id, delta=text)

def _completed(item_id: str) -> dict[str, object]:
    return _frame("item/completed", item={"id": item_id, "type": "agentMessage", "text": ""})

def _usage(input_tokens: int = 40) -> dict[str, object]:
    tokens = {"inputTokens": input_tokens, "outputTokens": 15, "totalTokens": input_tokens + 15}
    return _frame("thread/tokenUsage/updated", tokenUsage={"last": tokens, "total": tokens})

def _replay_frames() -> tuple[dict[str, object], ...]:
    return (_content("msg_0", _PAIR), _completed("msg_0"), _usage(),
            _content("msg_1", _PAIR), _completed("msg_1"))

def _active_state(*, suppress_tools: bool = True, zero_canon: bool = False) -> fsm.ProtocolState:
    return fsm.ProtocolState(phase=fsm.ProtocolPhase.TURN_ACTIVE, epoch=1, next_request_id=5, thread_id=_THREAD,
                             turn_id=_TURN, suppress_tools=suppress_tools, zero_canon=zero_canon)

def _codex_chunks(frames: tuple[dict[str, object], ...]):
    state = _active_state()
    for frame in frames:
        state, effects = fsm.transition(state, fsm.ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=frame))
        chunk = codex_v2_effects_to_chunk(effects, frame)
        assert chunk is not None, frame["method"]
        yield chunk

def _discard_sse(_kind: str, _payload: object) -> bool:
    return True

def _bridge(config: BridgeTurnConfig, *, emulate_tools: bool = True) -> LiveToolStreamBridge:
    return LiveToolStreamBridge(emulate_tools=emulate_tools, sse_writer=_discard_sse, config=config)

def _forward(bridge: LiveToolStreamBridge, deltas: Iterable[Mapping[str, object]]) -> None:
    for delta in deltas:
        choice = _mapping(_mapping(cast("list[object]", delta["choices"])[0])["delta"])
        assert "_bridge_provenance" not in delta and "_bridge_provenance" not in choice
        if content := choice.get("content"):
            assert isinstance(content, str)
            bridge.on_sse_event("content", content)

def _drive(bridge: LiveToolStreamBridge, frames: tuple[dict[str, object], ...]):
    chunks = tuple(_codex_chunks(frames))
    _forward(bridge, stream_assembled_deltas(chunks, bridge=bridge))
    return chunks

def test_wired_suppressed_replay_reconciles_at_usage_boundary() -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active"))
    frames = _replay_frames()
    first, completed, usage, repeated, _, _ = _drive(bridge, (*frames[:3], _usage(41), *frames[3:]))
    assert _mapping(first.raw.get("_bridge_provenance")).get("item_id") == "msg_0"
    assembler = TurnStreamAssembler()
    assembler.process_chunk(first)
    assert _mapping(completed.raw.get("_bridge_provenance")).get("pass_boundary", False) is False
    assert assembler.process_chunk(completed).pass_boundary is False
    provenance = _mapping(usage.raw.get("_bridge_provenance"))
    boundary = assembler.process_chunk(usage)
    assert provenance.get("pass_boundary") is boundary.pass_boundary is True
    assert provenance.get("suppressed_turn") is boundary.suppressed_turn is True
    assert _mapping(repeated.raw.get("_bridge_provenance", {})).get("pass_boundary", False) is False
    result = bridge.finalize()
    assert tuple(call.function.name for call in result.tool_calls) == ("read_file", "terminal")
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.pass_boundaries == (True,) and bridge.finalize() is result

def test_usage_after_reasoning_summary_but_before_content_is_not_a_boundary() -> None:
    reasoning = _frame("item/reasoning/summaryTextDelta", itemId="reason_0", summaryIndex=0, delta="thinking")
    event = fsm.ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=reasoning)
    state, effects = fsm.transition(_active_state(), event)
    assert any(effect.kind is EffectKind.EMIT_DELTA for effect in effects) and state.saw_content_delta is False
    usage = _usage()
    _, effects = fsm.transition(state, fsm.ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=usage))
    chunk = codex_v2_effects_to_chunk(effects, usage)
    assert chunk is not None
    provenance = _mapping(chunk.raw.get("_bridge_provenance", {}))
    assert provenance.get("pass_boundary", False) is TurnStreamAssembler().process_chunk(chunk).pass_boundary is False

@pytest.mark.parametrize(("left", "right", "expected_names"), (
    ((_READ,), _READ, ("read_file", "read_file")),
    (("<tool_call>" + _HEAD,), _TAIL, ()),
    (("<tool", "_call>" + _HEAD), _TAIL, ()),
    (("<tool",), "_call>" + _HEAD + _TAIL, ()),
), ids=("legitimate-AA", "split-XML", "split-opening-tag", "split-opening-across-items"))
def test_item_completion_closes_item_without_creating_a_pass(
    left: tuple[str, ...], right: str, expected_names: tuple[str, ...],
) -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active", max_open_items=1))
    prefix = tuple(_content("msg_0", part) for part in left)
    frames = (*prefix, _completed("msg_0"), _content("msg_1", right), _completed("msg_1"))
    *first, completed, _, _ = _drive(bridge, frames)
    provenance = _mapping(completed.raw.get("_bridge_provenance"))
    assembler = TurnStreamAssembler()
    for chunk in first:
        assembler.process_chunk(chunk)
    done = assembler.process_chunk(completed)
    assert provenance.get("item_id") == done.item_id == "msg_0"
    assert provenance.get("item_completed") is done.item_completed is True
    assert provenance.get("pass_boundary", False) is done.pass_boundary is False
    assert tuple(call.function.name for call in bridge.finalize().tool_calls) == expected_names
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.pass_boundaries == ()

@pytest.mark.parametrize(("method", "item_type"), (
    ("item/started", "custom_tool_call"), ("item/started", "commandExecution"),
    ("codex/event/exec_command_begin", None), ("item/completed", "mcpToolCall"),
))
def test_native_tool_events_fail_closed_only_on_suppressed_turns(method: str, item_type: str | None) -> None:
    params: dict[str, object] = {} if item_type is None else {"item": {"id": "native_0", "type": item_type}}
    event = fsm.ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=_frame(method, **params))
    _, blocked = fsm.transition(_active_state(), event)
    assert any(
        (e.kind is EffectKind.EMIT_PROGRESS and _mapping(e.payload).get("blocked_native_tool") is True
         and _mapping(e.payload).get("blocked_method") == method)
        or (e.kind is EffectKind.EMIT_ERROR and _mapping(e.payload).get("code") == _NATIVE_ERROR)
        for e in blocked
    )
    assert not any(e.kind is EffectKind.EMIT_DELTA for e in blocked)
    for state in (_active_state(suppress_tools=False), _active_state(suppress_tools=True, zero_canon=True)):
        _, effects = fsm.transition(state, event)
        for effect in effects:
            if isinstance(effect.payload, Mapping):
                assert "blocked_native_tool" not in effect.payload
                assert effect.kind is not EffectKind.EMIT_ERROR or effect.payload.get("code") != _NATIVE_ERROR

@pytest.mark.parametrize(("frames", "max_item_bytes", "expected_count", "mismatch"), (
    (_replay_frames(), 131072, 4, True),
    (_replay_frames(), 16, 4, True),
    ((_content("msg_0", _READ), _completed("msg_0")), 131072, 1, False),
    ((_content("msg_0", _INVOKE + "<tool_call>" + _HEAD), _completed("msg_0"),
      _content("msg_1", _TAIL), _completed("msg_1")), 131072, None, True),
), ids=("replay", "overflow", "clean-single-pass", "mixed-invoke-split"))
def test_shadow_returns_legacy_calls_and_records_mismatch(
    frames: tuple[dict[str, object], ...], max_item_bytes: int, expected_count: int | None, mismatch: bool,
) -> None:
    legacy_bridge = _bridge(BridgeTurnConfig(mode="legacy"))
    _drive(legacy_bridge, frames)
    legacy_result = legacy_bridge.finalize()
    bridge = _bridge(BridgeTurnConfig(mode="shadow", max_item_bytes=max_item_bytes))
    _drive(bridge, frames)
    result = bridge.finalize()
    if expected_count is not None:
        assert len(result.tool_calls) == expected_count and result.text == ""
    else:
        assert len(result.tool_calls) >= 1
    assert tuple((c.function.name, c.function.arguments) for c in result.tool_calls) == tuple(
        (c.function.name, c.function.arguments) for c in legacy_result.tool_calls
    )
    assert result.text == legacy_result.text
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.shadow_mismatch is mismatch
    assert legacy_bridge.last_snapshot() is None and bridge.finalize() is result

@pytest.mark.parametrize(("emulate_tools", "text"), ((True, "hello"), (False, _READ)), ids=("text-only", "toolless"))
def test_text_only_finalize_is_idempotent_and_publishes_snapshot(emulate_tools: bool, text: str) -> None:
    bridge = _bridge(BridgeTurnConfig(mode="active"), emulate_tools=emulate_tools)
    _drive(bridge, (_content("msg_0", text), _completed("msg_0")))
    result = bridge.finalize()
    assert result.text == text and result.tool_calls == ()
    assert bridge.finalize() is result and (not emulate_tools or bridge.last_snapshot() is not None)

def test_execute_stdio_turn_binds_bridge_for_implicit_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_TURN_LEDGER_MODE", "active")
    monkeypatch.setattr(
        stdio_resident_delta, "build_turn_request_from_ctx",
        lambda *_a: {"model": "m", "prompt": "p", "turn_context": {}},
    )
    chunks = tuple(_codex_chunks(_replay_frames()))
    def execute_chat(*_args: object, **_kwargs: object):
        return stream_assembled_deltas(chunks)
    cfg = SimpleNamespace(max_turn_output_bytes=1048576)
    adapter = SimpleNamespace(id="codex", _config=cfg, _driver=None, _runtime=None, execute_chat=execute_chat)
    ctx = cast("TurnContext", cast("object", SimpleNamespace(
        emulate_tools=True, handler=None, model="m", effort="high", owner_hash="h",
        resident_identity=None, tool_schemas=None, tool_choice=None, keepalive=None, terminal_validator=None,
        cancel_event=None, register_pgid=None,
    )))
    result = execute_stdio_turn(adapter, "codex-app-server-v2", ctx, _discard_sse)
    assert tuple(c.function.name for c in result.tool_calls) == ("read_file", "terminal")

def test_cancel_uses_strict_epoch_pinned_by_start_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "true")
    payload = {"threadId": _THREAD, "input": [{"type": "text", "text": "hello"}]}
    start = fsm.ProtocolEvent(kind=EventKind.START_TURN, payload=payload)
    for phase in fsm.ProtocolPhase:
        idle = fsm.ProtocolState(phase=phase, thread_id=_THREAD, strict_epoch=False)
        started, effects = fsm.transition(idle, start)
        sent = [e for e in effects if e.kind is EffectKind.SEND_FRAME]
        if any(_mapping(e.payload).get("method") == "turn/start" for e in sent):
            break
    else:
        pytest.fail("START_TURN did not send turn/start")
    assert started.strict_epoch is True
    active = replace(started, phase=fsm.ProtocolPhase.TURN_ACTIVE, turn_id=_TURN)
    monkeypatch.setenv("BRIDGE_FSM_STRICT_EPOCH", "false")
    cancel = fsm.ProtocolEvent(kind=EventKind.CANCEL_TURN)
    cancelled, first = fsm.transition(active, cancel)
    _, second = fsm.transition(cancelled, cancel)
    assert [_mapping(e.payload).get("method") for e in first if e.kind is EffectKind.SEND_FRAME] == ["turn/interrupt"]
    assert not any(e.kind is EffectKind.SEND_FRAME for e in second)

def test_sampling_guard_security_posture() -> None:
    validate_suppressed_posture(suppress_tools=True, sandbox_policy="read-only", approval_policy="never")
    bad_policies = (("readOnly", "never"), ("danger-full-access", "never"), ("read-only", "on-request"))
    for sandbox, approval in bad_policies:
        with pytest.raises(SecurityPostureViolation):
            validate_suppressed_posture(suppress_tools=True, sandbox_policy=sandbox, approval_policy=approval)

def test_codex_suppression_features_and_legacy_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY", raising=False)
    features = _mapping(suppression.build_codex_suppression_config().get("features"))
    cli_args = suppression.build_codex_suppression_cli_args()
    for name in _DISABLED_FEATURES:
        assert features.get(name) is False
        assert any(f"features.{name}=false" in arg for arg in cli_args)
    legacy = suppression.build_codex_suppression_config(env={"BRIDGE_SUPPRESS_CUSTOM_TOOL_POLICY": "legacy"})
    legacy_features = _mapping(legacy.get("features"))
    assert all(name not in legacy_features for name in _LEGACY_EXCLUDED_FEATURES)

def test_marginal_core_memory_and_worst_case_cpu() -> None:
    frames = (("msg_pad", "p" * 98_304, True), *(("msg_work", f"delta-{i:02d} ", i == 66) for i in range(67)),
              ("msg_call", _READ, True), ("msg_end", "done", True))
    def profile_turn() -> tuple[ItemXmlFramer, ToolPassLedger]:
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
    def batch_ns(turns: int) -> int:
        start = time.perf_counter_ns()
        for _ in range(turns):
            profile_turn()
        return time.perf_counter_ns() - start
    samples = 760
    gc.collect()
    tracemalloc.start()
    try:
        base_bytes, _ = tracemalloc.get_traced_memory()
        live_turns = [profile_turn() for _ in range(samples)]
        live_bytes, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    live_turns.clear()
    assert (live_bytes - base_bytes) / samples <= 150 * 1024
    profile_turn()
    timings = sorted(batch_ns(1) for _ in range(samples))
    assert timings[ceil(0.95 * samples) - 1] <= 12_000_000
    batches = [(batch_ns(32), batch_ns(64)) for _ in range(5)]
    assert median(large / max(small, 1) for small, large in batches) <= 2.20
