"""Регрессии восстановления текста `agentMessage` из `item/completed` и INFO-лога политики commentary."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

import pytest

from core.request_retry_resident import EmptyResultDiagAccumulator, check_empty_terminal
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_POLICY_ENV,
    CommentaryTurnTracker,
    evaluate_commentary_turn_end,
    extract_completed_agent_message_text,
)
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.codex_protocol_fsm import EffectKind, EventKind, ProtocolPhase, ProtocolState
from core.stdio_resident.protocol_driver import DecodedChunk
from core.telemetry_log_wiring import RESIDENT_INFO_LOGGERS, configure_resident_info_loggers

_THREAD, _TURN = "thread-1", "turn-1"


def _decode(driver: CodexAppServerV2Driver, method: str, **params: object) -> DecodedChunk | None:
    frame = {"jsonrpc": "2.0", "method": method, "params": {"threadId": _THREAD, **params}}
    return driver.decode_line(json.dumps(frame, ensure_ascii=False) + "\n")


def _active_driver(*, suppress_tools: bool = True) -> CodexAppServerV2Driver:
    driver = CodexAppServerV2Driver()
    driver._state = ProtocolState(
        phase=ProtocolPhase.THREAD_READY, thread_id=_THREAD, suppress_tools=suppress_tools,
    )
    driver.encode_turn("Выполни проверку.")
    _decode(driver, "turn/started", turn={"id": _TURN})
    return driver


@pytest.mark.parametrize(
    ("method", "params", "expected"),
    [
        ("item/completed", {"item": {"type": "agentMessage", "text": "DONE_OK"}}, "DONE_OK"),
        ("item/completed", {"item": {"type": "agentMessage", "text": ""}}, ""),
        ("item/completed", {"item": {"type": "agentMessage", "text": 123}}, ""),
        ("item/completed", {"item": {"type": "reasoning", "text": "secret"}}, ""),
        ("item/started", {"item": {"type": "agentMessage", "text": "DONE_OK"}}, ""),
        ("item/completed", None, ""),
    ],
)
def test_extract_completed_agent_message_text(
    method: str, params: Mapping[str, object] | None, expected: str,
) -> None:
    assert extract_completed_agent_message_text(method, params) == expected


def test_item_completed_recovers_final_answer_text_without_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _active_driver()
    chunk = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": "DONE_OK"},
    )
    assert chunk is not None
    assert chunk.text == "DONE_OK"
    assert chunk.progress is True

    diag = EmptyResultDiagAccumulator(model="gpt-6.1-sol")
    diag.observe(chunk)
    has_semantics = bool(chunk.text or chunk.tool_calls)
    assert has_semantics is True

    terminal = _decode(driver, "turn/completed", turn={"id": _TURN, "status": "completed"})
    assert terminal is not None and terminal.is_terminal is True
    diag.observe(terminal)
    # Не должен бросать empty_result при восстановленном тексте item.text.
    check_empty_terminal(
        {"_retry_empty_result_detection_enabled": True},
        has_semantics,
        diag=diag.snapshot(),
    )


def test_item_completed_does_not_duplicate_after_streamed_deltas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _active_driver()
    delta = _decode(
        driver, "item/agentMessage/delta", turnId=_TURN, itemId="msg-1", delta="DONE_OK",
    )
    assert delta is not None and delta.text == "DONE_OK"

    completed = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": "DONE_OK"},
    )
    assert completed is not None
    assert completed.text == ""
    assert not any(e.kind is EffectKind.EMIT_DELTA for e in driver._last_effects)


def test_item_completed_ignores_wrong_turn_id() -> None:
    state = ProtocolState(
        phase=ProtocolPhase.TURN_ACTIVE, thread_id=_THREAD, turn_id=_TURN, suppress_tools=True,
    )
    frame = {
        "jsonrpc": "2.0",
        "method": "item/completed",
        "params": {
            "threadId": _THREAD,
            "turnId": "turn-other",
            "item": {"id": "msg-x", "type": "agentMessage", "phase": "final_answer", "text": "LEAK"},
        },
    }
    nxt, effects = fsm.transition(state, fsm.ProtocolEvent(EventKind.SERVER_FRAME, frame))
    assert effects == ()
    assert nxt.saw_content_delta is False


@pytest.mark.parametrize(
    ("state_turn_id", "include_turn_id"),
    [
        (None, True),
        (None, False),
        (_TURN, True),
        (_TURN, False),
    ],
)
def test_item_completed_with_none_or_missing_turn_id_emits_zero_content(
    state_turn_id: str | None,
    include_turn_id: bool,
) -> None:
    state = ProtocolState(
        phase=ProtocolPhase.TURN_ACTIVE,
        thread_id=_THREAD,
        turn_id=state_turn_id,
        suppress_tools=True,
    )
    params: dict[str, object] = {
        "threadId": _THREAD,
        "item": {"id": "msg-none", "type": "agentMessage", "phase": "final_answer", "text": "LEAK"},
    }
    if include_turn_id:
        params["turnId"] = None
    frame = {"jsonrpc": "2.0", "method": "item/completed", "params": params}
    nxt, effects = fsm.transition(state, fsm.ProtocolEvent(EventKind.SERVER_FRAME, frame))
    assert not any(e.kind is EffectKind.EMIT_DELTA for e in effects)
    assert nxt.saw_content_delta is False
    if state_turn_id is None:
        assert effects == ()


def test_item_completed_recovers_text_in_default_off_mode_without_tool_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(COMMENTARY_POLICY_ENV, raising=False)
    driver = _active_driver(suppress_tools=False)
    assert driver.protocol_state.suppress_tools is False
    assert driver.protocol_state.track_commentary is False
    assert driver.protocol_state.saw_content_delta is False

    chunk = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": "DONE_OFF_MODE"},
    )
    assert chunk is not None
    assert chunk.text == "DONE_OFF_MODE"
    assert chunk.progress is True
    assert driver.protocol_state.saw_content_delta is True


def test_multipass_commentary_then_final_answer_without_deltas_recovers_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _active_driver(suppress_tools=True)

    pass1 = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-1", "type": "agentMessage", "phase": "commentary", "text": "Проверяю файлы."},
    )
    assert pass1 is not None
    assert pass1.text == "Проверяю файлы."
    assert pass1.raw["_bridge_provenance"]["pass_boundary"] is True
    assert driver.protocol_state.saw_content_delta is False

    pass2 = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-2", "type": "agentMessage", "phase": "final_answer", "text": "DONE_OK"},
    )
    assert pass2 is not None
    assert pass2.text == "DONE_OK"
    assert pass2.raw["_bridge_provenance"]["pass_boundary"] is False
    assert driver.protocol_state.saw_content_delta is True

    # Повторный item/completed на том же пассе не дублирует контент.
    dup = _decode(
        driver,
        "item/completed",
        turnId=_TURN,
        item={"id": "msg-3", "type": "agentMessage", "phase": "final_answer", "text": "DUP"},
    )
    assert dup is not None and dup.text == ""


@pytest.mark.parametrize(
    ("raw_phase", "expected_phase"),
    [
        ("commentary", "commentary"),
        ("final_answer", "final_answer"),
        ("analysis", "analysis"),
        (None, "none"),
        ("evil\r\nINJECT=1", "unknown"),
    ],
)
def test_commentary_policy_decision_info_log_sanitizes_and_wires_to_sink(
    raw_phase: str | None,
    expected_phase: str,
) -> None:
    logger_name = "core.stdio_resident.codex_commentary_policy"
    assert logger_name in RESIDENT_INFO_LOGGERS

    sink_lines: list[str] = []
    saved_loggers: list[tuple[logging.Logger, int, list[logging.Handler], bool]] = [
        (lg, lg.level, list(lg.handlers), lg.propagate)
        for lg in (logging.getLogger(name) for name in RESIDENT_INFO_LOGGERS)
    ]
    try:
        for lg, _, _, _ in saved_loggers:
            lg.handlers = []
            lg.propagate = True
        configure_resident_info_loggers(sink_lines.append)
        tracker = CommentaryTurnTracker(
            evaluator=lambda **kw: evaluate_commentary_turn_end(mode="enforce", **kw),
        )
        secret_text = "TOP_SECRET_PROMPT_PAYLOAD_999"
        if raw_phase is not None:
            tracker.observe(
                DecodedChunk(
                    text=secret_text,
                    progress=True,
                    raw={
                        "params": {
                            "item": {"id": "m1", "type": "agentMessage", "text": secret_text},
                        },
                        "_bridge_provenance": {"item_id": "m1", "item_completed": True},
                    },
                ),
                phase=raw_phase,
                native_tool=False,
            )
        tracker.observe(
            DecodedChunk(
                is_terminal=True,
                raw={"params": {"turn": {"id": _TURN, "status": "completed"}}},
            ),
            phase=None,
            native_tool=False,
        )
    finally:
        for lg, old_level, old_handlers, old_propagate in saved_loggers:
            for handler in list(lg.handlers):
                if handler not in old_handlers:
                    lg.removeHandler(handler)
                    handler.close()
            lg.handlers = list(old_handlers)
            lg.setLevel(old_level)
            lg.propagate = old_propagate

    assert len(sink_lines) == 1
    line = sink_lines[0]
    assert line.startswith("commentary_policy_decision ")
    assert f"phase={expected_phase}" in line.split()
    assert secret_text not in line
    assert "INJECT" not in line
    assert "\r" not in line and "\n" not in line
