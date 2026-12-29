"""Сквозная передача фазы сообщения от протокола к оценке хода."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident.codex_commentary_policy import COMMENTARY_POLICY_ENV, CommentaryMode
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from core.stdio_resident.protocol_driver import DecodedChunk

_THREAD, _ITEM = "thread-1", "msg-1"
_TEXT = "Продолжаю причинный разбор и проверю оставшиеся файлы."


def _decode(driver: CodexAppServerV2Driver, method: str, **params: object) -> DecodedChunk | None:
    frame = {"jsonrpc": "2.0", "method": method, "params": {"threadId": _THREAD, **params}}
    return driver.decode_line(json.dumps(frame, ensure_ascii=False) + "\n")


def _driver(
    *, suppress_tools: bool = True, enforce_instructions: bool = False
) -> CodexAppServerV2Driver:
    driver = CodexAppServerV2Driver()
    driver._state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.THREAD_READY, thread_id=_THREAD, suppress_tools=suppress_tools,
        developer_instructions_enforce=enforce_instructions,
    )
    return driver


def _start(
    driver: CodexAppServerV2Driver, turn: str, ctx: dict[str, object] | None = None
) -> None:
    driver.encode_turn("Проверь файлы.", ctx)
    _decode(driver, "turn/started", turn={"id": turn})


def _message(
    driver: CodexAppServerV2Driver, turn: str, phase: str, text: str, *, item_id: str = _ITEM,
) -> DecodedChunk:
    delta = _decode(driver, "item/agentMessage/delta", turnId=turn, itemId=item_id, delta=text)
    assert delta is not None and delta.text == text
    progress = _decode(
        driver, "item/completed", turnId=turn,
        item={"id": item_id, "type": "agentMessage", "phase": phase, "text": text},
    )
    assert progress is not None and progress.progress
    return progress


def _complete(driver: CodexAppServerV2Driver, turn: str, status: str = "completed") -> DecodedChunk:
    terminal = _decode(driver, "turn/completed", turn={"id": turn, "status": status})
    assert terminal is not None and terminal.is_terminal
    return terminal


def _decision(chunk: DecodedChunk) -> object:
    return chunk.raw.get("_bridge_provenance", {}).get("commentary_decision")


@pytest.mark.parametrize(
    ("mode", "phase", "text", "action", "reason"),
    [
        ("off", "commentary", _TEXT, None, None),
        ("shadow", "commentary", _TEXT, "shadow_flag", "commentary_only_incomplete"),
        ("enforce", "commentary", _TEXT, "continue_once", "commentary_only_incomplete"),
        ("enforce", "final_answer", _TEXT, "stop", "not_commentary"),
        ("enforce", "commentary", "Какие файлы проверить?\n\n ", "stop", "approval_or_question_veto"),
    ],
)
def test_decode_line_classifies_completed_turn(
    monkeypatch: pytest.MonkeyPatch, mode: CommentaryMode, phase: str, text: str,
    action: str | None, reason: str | None,
) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, mode)
    driver = _driver()
    _start(driver, "turn-1")
    progress = _message(driver, "turn-1", phase, text)
    provenance = progress.raw["_bridge_provenance"]
    assert provenance["item_completed"] is True
    assert provenance["pass_boundary"] is (phase == "commentary")
    assert provenance.get("agent_message_phase") == (None if mode == "off" else phase)
    assert driver._last_effects[-1].payload.get("agent_message_phase") == (
        None if mode == "off" else phase
    )
    terminal = _complete(driver, "turn-1")
    if mode == "off":
        expected_raw = {
            "jsonrpc": "2.0", "method": "turn/completed",
            "params": {"threadId": _THREAD, "turn": {"id": "turn-1", "status": "completed"}},
        }
        assert json.dumps(terminal.raw) == json.dumps(expected_raw)
        assert _decision(terminal) is None
    else:
        assert _decision(terminal) == {
            "action": action, "reason": reason, "should_continue": action == "continue_once",
            "continuations_used": int(action == "continue_once"),
        }


def test_continuation_cap_and_reset_on_new_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver(enforce_instructions=True)
    _start(driver, "turn-1")
    _message(driver, "turn-1", "commentary", _TEXT)
    first = _complete(driver, "turn-1")
    assert _decision(first) == {
        "action": "continue_once", "reason": "commentary_only_incomplete",
        "should_continue": True, "continuations_used": 1,
    }
    assert _decode(driver, "turn/completed", turn={"id": "turn-1", "status": "completed"}) is None

    _start(driver, "turn-2", {"_commentary_continuation": True})
    _message(driver, "turn-2", "commentary", _TEXT)
    second = _complete(driver, "turn-2")
    assert _decision(second) == {
        "action": "stop", "reason": "continuation_cap_reached",
        "should_continue": False, "continuations_used": 1,
    }

    assert driver.prepare_turn(None, {"suppress_builtin_tools": True})
    _start(driver, "turn-3")
    _message(driver, "turn-3", "commentary", _TEXT)
    assert _decision(_complete(driver, "turn-3")) == _decision(first)


@pytest.mark.parametrize("tool_mode", ["native", "emulated"])
def test_tool_calls_suppress_terminal_decision(monkeypatch: pytest.MonkeyPatch, tool_mode: str) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver(suppress_tools=tool_mode == "emulated")
    _start(driver, "turn-1")
    if tool_mode == "native":
        _decode(
            driver, "item/completed", turnId="turn-1",
            item={"id": "tool-1", "type": "mcpToolCall"},
        )
    else:
        for delta in ('<tool_ca', 'll>{"name":"read_file","arguments":{"path":"a.py"}}</tool_call>'):
            _decode(driver, "item/agentMessage/delta", turnId="turn-1", itemId="tool-1", delta=delta)
    _message(driver, "turn-1", "commentary", _TEXT)
    assert _decision(_complete(driver, "turn-1")) is None


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_unsuccessful_terminal_has_no_decision(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    driver = _driver()
    _start(driver, "turn-1")
    _message(driver, "turn-1", "commentary", _TEXT)
    assert _decision(_complete(driver, "turn-1", status)) is None


def test_mode_is_pinned_until_next_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "off")
    driver = _driver()
    _start(driver, "turn-1")
    assert driver._ctx().commentary_tracker is None
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "shadow")
    progress = _message(driver, "turn-1", "commentary", _TEXT)
    assert "agent_message_phase" not in progress.raw["_bridge_provenance"]
    assert _decision(_complete(driver, "turn-1")) is None

    _start(driver, "turn-2")
    _message(driver, "turn-2", "commentary", _TEXT)
    assert _decision(_complete(driver, "turn-2")) == {
        "action": "shadow_flag", "reason": "commentary_only_incomplete",
        "should_continue": False, "continuations_used": 0,
    }


def test_commentary_policy_line_budgets() -> None:
    resident = Path(__file__).resolve().parents[1] / "core" / "stdio_resident"
    assert (resident / "codex_driver.py").read_bytes().count(b"\n") <= 472
    assert (resident / "codex_protocol_fsm.py").read_bytes().count(b"\n") <= 375
    assert (resident / "codex_commentary_policy.py").read_bytes().count(b"\n") < 220
