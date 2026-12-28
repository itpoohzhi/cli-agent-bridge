from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import cast

import pytest

from adapters.stdio_resident_delta import stream_assembled_deltas
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident.codex_protocol_fsm import EventKind
from core.stdio_resident.codex_usage import codex_v2_effects_to_chunk
from core.stdio_resident.sampling_guard import is_pass_boundary_event
from core.stdio_resident.tool_pass import BridgeTurnConfig
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge
from core.stdio_resident.turn_stream import TurnStreamAssembler

_THREAD, _TURN = "thr_1", "turn_1"
_READ_ARGS: dict[str, object] = {"path": "a.py"}
_TERM_ARGS: dict[str, object] = {"cmd": "ls"}
_READ = '<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>'
_TERM = '<tool_call>{"name": "terminal", "arguments": {"cmd": "ls"}}</tool_call>'
_PAIR = _READ + _TERM
_EXPECTED_PAIR: tuple[tuple[str, Mapping[str, object]], ...] = (
    ("read_file", _READ_ARGS),
    ("terminal", _TERM_ARGS),
)


def _mapping(value: object) -> Mapping[str, object]:
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


def _frame(method: str, **params: object) -> dict[str, object]:
    return {"method": method, "params": {"threadId": _THREAD, "turnId": _TURN, **params}}


def _agent_item(item_id: str, *, phase: str | None = None) -> dict[str, object]:
    item: dict[str, object] = {"id": item_id, "type": "agentMessage", "text": ""}
    if phase is not None:
        item["phase"] = phase
    return item


def _reasoning_item(item_id: str) -> dict[str, object]:
    return {"id": item_id, "type": "reasoning", "summary": []}


def _started(item: Mapping[str, object]) -> dict[str, object]:
    return _frame("item/started", item=dict(item))


def _content(item_id: str, text: str) -> dict[str, object]:
    return _frame("item/agentMessage/delta", itemId=item_id, delta=text)


def _completed(item: Mapping[str, object]) -> dict[str, object]:
    return _frame("item/completed", item=dict(item))


def _usage(input_tokens: int = 40) -> dict[str, object]:
    tokens = {
        "inputTokens": input_tokens,
        "outputTokens": 15,
        "totalTokens": input_tokens + 15,
    }
    return _frame("thread/tokenUsage/updated", tokenUsage={"last": tokens, "total": tokens})


def _active_state(*, suppress_tools: bool = True) -> fsm.ProtocolState:
    return fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=1,
        next_request_id=5,
        thread_id=_THREAD,
        turn_id=_TURN,
        suppress_tools=suppress_tools,
        zero_canon=False,
    )


def _codex_chunks(frames: tuple[dict[str, object], ...]):
    state = _active_state()
    for frame in frames:
        event = fsm.ProtocolEvent(kind=EventKind.SERVER_FRAME, payload=frame)
        state, effects = fsm.transition(state, event)
        chunk = codex_v2_effects_to_chunk(effects, frame)
        if chunk is not None:
            yield frame, chunk


def _discard_sse(_kind: str, _payload: object) -> bool:
    return True


def _bridge() -> LiveToolStreamBridge:
    return LiveToolStreamBridge(
        emulate_tools=True,
        sse_writer=_discard_sse,
        config=BridgeTurnConfig(mode="active"),
    )


def _forward(bridge: LiveToolStreamBridge, deltas: Iterable[Mapping[str, object]]) -> None:
    for delta in deltas:
        choice = _mapping(_mapping(cast("list[object]", delta["choices"])[0])["delta"])
        assert "_bridge_provenance" not in delta and "_bridge_provenance" not in choice
        if content := choice.get("content"):
            assert isinstance(content, str)
            bridge.on_sse_event("content", content)


def _drive(bridge: LiveToolStreamBridge, frames: tuple[dict[str, object], ...]):
    paired = tuple(_codex_chunks(frames))
    chunks = tuple(chunk for _, chunk in paired)
    _forward(bridge, stream_assembled_deltas(chunks, bridge=bridge))
    return paired


def _assert_tool_calls(
    bridge: LiveToolStreamBridge,
    expected: tuple[tuple[str, Mapping[str, object]], ...],
) -> None:
    result = bridge.finalize()
    actual = tuple(
        (call.function.name, json.loads(call.function.arguments))
        for call in result.tool_calls
    )
    assert actual == expected
    assert bridge.finalize() is result


def _commentary_replay_frames(
    *,
    inter_pass_usage: bool,
) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    msg_0 = _agent_item("msg_0", phase="commentary")
    msg_0_done = _completed(msg_0)
    reasoning = _reasoning_item("rs_0")
    msg_1 = _agent_item("msg_1", phase="final_answer")
    middle: tuple[dict[str, object], ...] = (_usage(40),) if inter_pass_usage else ()
    frames = (
        _started(msg_0),
        _content("msg_0", _PAIR),
        msg_0_done,
        *middle,
        _started(reasoning),
        _completed(reasoning),
        _started(msg_1),
        _content("msg_1", _PAIR),
        _completed(msg_1),
        _usage(55),
    )
    return msg_0_done, frames


def test_run1_commentary_completion_deduplicates_without_intervening_usage() -> None:
    bridge = _bridge()
    msg_0_done, frames = _commentary_replay_frames(inter_pass_usage=False)
    paired = _drive(bridge, frames)
    assembler = TurnStreamAssembler()
    for frame, chunk in paired:
        assembled = assembler.process_chunk(chunk)
        if frame is msg_0_done:
            provenance = _mapping(chunk.raw.get("_bridge_provenance"))
            assert provenance.get("pass_boundary") is assembled.pass_boundary is True
            assert provenance.get("suppressed_turn") is assembled.suppressed_turn is True
            break
    else:
        pytest.fail("item/completed(msg_0) did not emit a chunk")
    _assert_tool_calls(bridge, _EXPECTED_PAIR)
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.pass_boundaries == (True,)


def test_run3_commentary_and_usage_boundary_is_idempotent() -> None:
    bridge = _bridge()
    _, frames = _commentary_replay_frames(inter_pass_usage=True)
    _drive(bridge, frames)
    _assert_tool_calls(bridge, _EXPECTED_PAIR)
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.pass_boundaries == (True,)


def test_duplicate_calls_within_same_commentary_message_preserved() -> None:
    bridge = _bridge()
    msg_0 = _agent_item("msg_0", phase="commentary")
    msg_1 = _agent_item("msg_1", phase="final_answer")
    frames = (
        _started(msg_0),
        _content("msg_0", _READ + _READ),
        _completed(msg_0),
        _started(msg_1),
        _content("msg_1", "done"),
        _completed(msg_1),
    )
    _drive(bridge, frames)
    _assert_tool_calls(bridge, (("read_file", _READ_ARGS), ("read_file", _READ_ARGS)))


def test_distinct_calls_across_commentary_and_final_answer_preserved() -> None:
    bridge = _bridge()
    msg_0 = _agent_item("msg_0", phase="commentary")
    msg_1 = _agent_item("msg_1", phase="final_answer")
    frames = (
        _started(msg_0),
        _content("msg_0", _READ),
        _completed(msg_0),
        _started(msg_1),
        _content("msg_1", _TERM),
        _completed(msg_1),
    )
    _drive(bridge, frames)
    _assert_tool_calls(bridge, _EXPECTED_PAIR)
    snapshot = bridge.last_snapshot()
    assert snapshot is not None and snapshot.pass_boundaries == (True,)


@pytest.mark.parametrize(
    ("method", "saw_delta_in_turn", "suppress_tools", "params"),
    (
        ("item/completed", True, False, {"item": _agent_item("msg_0", phase="commentary")}),
        ("item/completed", False, True, {"item": _agent_item("msg_0", phase="commentary")}),
        ("item/completed", True, True, {"item": _agent_item("msg_1", phase="final_answer")}),
        ("item/completed", True, True, {"item": _agent_item("msg_0", phase=None)}),
        ("item/completed", True, True, {"item": {"id": "msg_0", "type": "agentMessage", "phase": None}}),
        ("item/completed", True, True, {"item": {"id": "rs_0", "type": "reasoning", "phase": "commentary"}}),
        ("item/started", True, True, {"item": _agent_item("msg_0", phase="commentary")}),
    ),
    ids=(
        "suppress-tools-false",
        "no-delta-in-turn",
        "final-answer-phase",
        "phase-omitted",
        "phase-none",
        "reasoning-item-commentary",
        "item-started-commentary",
    ),
)
def test_commentary_pass_boundary_negative_guards(
    method: str,
    saw_delta_in_turn: bool,
    suppress_tools: bool,
    params: Mapping[str, object],
) -> None:
    assert (
        is_pass_boundary_event(
            method,
            saw_delta_in_turn=saw_delta_in_turn,
            suppress_tools=suppress_tools,
            params=params,
        )
        is False
    )
