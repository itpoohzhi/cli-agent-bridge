"""Сквозная передача фазы сообщения от протокола к оценке хода."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_POLICY_ENV,
    CommentaryAction,
    CommentaryMode,
    evaluate_commentary_turn_end,
    select_commentary_evaluator,
)

_THREAD, _TURN, _ITEM = "thread-1", "turn-1", "msg-1"
_TEXT = "Продолжаю причинный разбор и проверю оставшиеся файлы."


def _frame(method: str, params: Mapping[str, object]) -> fsm.ProtocolEvent:
    return fsm.ProtocolEvent(
        fsm.EventKind.SERVER_FRAME, {"method": method, "params": params}
    )


@pytest.mark.parametrize(
    ("mode", "phase", "action"),
    [
        ("off", "commentary", "stop"),
        ("shadow", "commentary", "shadow_flag"),
        ("enforce", "commentary", "continue_once"),
        ("enforce", "final_answer", "stop"),
    ],
)
def test_turn_end_preserves_phase_for_policy(
    mode: CommentaryMode, phase: str, action: CommentaryAction
) -> None:
    evaluator = select_commentary_evaluator({COMMENTARY_POLICY_ENV: mode})
    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        thread_id=_THREAD,
        turn_id=_TURN,
        suppress_tools=True,
    )
    ids = {"threadId": _THREAD, "turnId": _TURN}
    state, (delta,) = fsm.transition(
        state,
        _frame("item/agentMessage/delta", {**ids, "itemId": _ITEM, "delta": _TEXT}),
    )
    assert delta.kind is fsm.EffectKind.EMIT_DELTA
    state, (progress,) = fsm.transition(
        state,
        _frame(
            "item/completed",
            {**ids, "item": {"id": _ITEM, "type": "agentMessage", "phase": phase}},
        ),
    )
    assert progress.kind is fsm.EffectKind.EMIT_PROGRESS
    assert progress.payload["item_completed"] is True
    assert progress.payload.get("pass_boundary", False) is (phase == "commentary")
    last_phase, text = progress.payload["agent_message_phase"], delta.payload["delta"]
    assert isinstance(last_phase, str) and last_phase == phase
    assert isinstance(text, str) and text == _TEXT
    state, (terminal,) = fsm.transition(
        state,
        _frame(
            "turn/completed",
            {"threadId": _THREAD, "turn": {"id": _TURN, "status": "completed"}},
        ),
    )
    assert state.phase is fsm.ProtocolPhase.COMPLETED
    assert terminal.kind is fsm.EffectKind.EMIT_TERMINAL
    if evaluator is None:
        assert mode == "off"
        decision = evaluate_commentary_turn_end(
            mode=mode,
            last_phase=last_phase,
            tool_calls_count=0,
            continuations_used=0,
            text=text,
        )
    else:
        decision = evaluator(
            last_phase=last_phase, tool_calls_count=0, continuations_used=0, text=text
        )
    assert decision.action == action


def test_commentary_policy_line_budgets() -> None:
    resident = Path(__file__).resolve().parents[1] / "core" / "stdio_resident"
    assert (resident / "codex_protocol_fsm.py").read_bytes().count(b"\n") <= 375
    assert (resident / "codex_commentary_policy.py").read_bytes().count(b"\n") < 200
