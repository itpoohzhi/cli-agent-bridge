from __future__ import annotations

import threading
from typing import Any, NamedTuple

import pytest

from core.claude_resume_delta import (
    ResumeLedger,
    is_resume_delta_enabled,
    resolve_reasoning_effort,
    resume_delta_turn,
    select_resume_messages,
)
from core.claude_session import SessionLease, SessionMode, SessionPlan


class FakeTurn(NamedTuple):
    req: dict[str, Any]
    prompt: str
    images: list[Any]
    tools: list[Any]
    mode_spec: object
    session_plan: SessionPlan | None = None


def _prompt_for(req: dict[str, Any], tools: Any, images: list[Any], spec: Any) -> str:
    return "|".join(str(m.get("content")) for m in req["messages"])


def _images_for(req: dict[str, Any]) -> list[Any]:
    return [m["img"] for m in req["messages"] if "img" in m]


def _user(text: str, **extra: Any) -> dict[str, Any]:
    return {"role": "user", "content": text, **extra}


def _asst(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _run(msgs: list[dict[str, Any]], mode: SessionMode, ledger: ResumeLedger, sid: str = "s1") -> FakeTurn:
    req: dict[str, Any] = {"messages": msgs}
    turn = FakeTurn(req, _prompt_for(req, [], [], None), _images_for(req), [], None)
    lease = SessionLease("k", sid, mode, threading.Lock())
    return resume_delta_turn(turn, lease, "k", _prompt_for, _images_for, ledger)


@pytest.mark.parametrize(
    ("req", "expected"),
    [
        ({"reasoning_effort": " HIGH ", "reasoning": {"effort": "low"}}, "high"),
        ({"reasoning": {"effort": " Low "}}, "low"),
        ({"reasoning_effort": "", "reasoning": {"effort": "medium"}}, "medium"),
        ({"reasoning_effort": 5, "reasoning": {"effort": "max"}}, "max"),
        ({"reasoning_effort": "  ", "reasoning": {"effort": None}}, None),
        ({"reasoning": "high"}, None),
        ({}, None),
    ],
)
def test_effort_precedence(req: dict[str, Any], expected: str | None) -> None:
    assert resolve_reasoning_effort(req) == expected


def test_append_only_delta() -> None:
    ledger = ResumeLedger()
    first = [_user("u1")]
    _ = _run(first, SessionMode.CREATE, ledger)
    out = _run([*first, _asst("a1"), _user("u2")], SessionMode.RESUME, ledger)
    assert out.prompt == "u2"
    assert out.session_plan == SessionPlan(SessionMode.RESUME, "s1")


def test_tool_result_delta() -> None:
    ledger = ResumeLedger()
    first = [_user("u1")]
    _ = _run(first, SessionMode.CREATE, ledger)
    call = {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}]}
    tool = {"role": "tool", "content": "result", "tool_call_id": "t1"}
    out = _run([*first, call, tool], SessionMode.RESUME, ledger)
    assert out.prompt == "result"


def test_delta_images_come_only_from_delta() -> None:
    ledger = ResumeLedger()
    first = [_user("u1", img="old")]
    _ = _run(first, SessionMode.CREATE, ledger)
    out = _run([*first, _asst("a1"), _user("u2", img="new")], SessionMode.RESUME, ledger)
    assert (out.prompt, out.images) == ("u2", ["new"])


def test_edit_and_rewind_fall_back_to_full() -> None:
    ledger = ResumeLedger()
    _ = _run([_user("u1"), _asst("a1"), _user("u2")], SessionMode.CREATE, ledger)
    edited = [_user("u1 edited"), _asst("a1"), _user("u2"), _user("u3")]
    assert _run(edited, SessionMode.RESUME, ledger).prompt == "u1 edited|a1|u2|u3"
    _ = _run([_user("u1"), _asst("a1"), _user("u2")], SessionMode.CREATE, ledger, "s2")
    rewound = [_user("u1")]
    assert _run(rewound, SessionMode.RESUME, ledger, "s2").prompt == "u1"


def test_system_tail_and_missing_entry_fall_back() -> None:
    ledger = ResumeLedger()
    first = [_user("u1")]
    _ = _run(first, SessionMode.CREATE, ledger)
    sys_tail = [*first, {"role": "developer", "content": "rules"}]
    assert _run(sys_tail, SessionMode.RESUME, ledger).prompt == "u1|rules"
    cold = _run([_user("a"), _user("b")], SessionMode.RESUME, ResumeLedger(), "other")
    assert cold.prompt == "a|b"
    assert select_resume_messages(ResumeLedger(), "k", "s1", first) is None


def test_create_records_and_next_resume_hits() -> None:
    ledger = ResumeLedger()
    first = [_user("u1")]
    created = _run(first, SessionMode.CREATE, ledger)
    assert created.prompt == "u1"
    assert created.session_plan == SessionPlan(SessionMode.CREATE, "s1")
    assert ledger.get("k", "s1") is not None
    assert _run([*first, _user("u2")], SessionMode.RESUME, ledger).prompt == "u2"
    assert _run([*first, _user("u2"), _user("u3")], SessionMode.RESUME, ledger).prompt == "u3"


def test_ledger_lru_bound() -> None:
    ledger = ResumeLedger(max_entries=2)
    ledger.record("k", "a", [_user("1")])
    ledger.record("k", "b", [_user("2")])
    assert ledger.get("k", "a") is not None  # touch: a становится свежим
    ledger.record("k", "c", [_user("3")])
    assert len(ledger) == 2
    assert ledger.get("k", "b") is None
    assert ledger.get("k", "a") is not None
    assert ledger.get("k", "c") is not None


def test_ledger_stores_digest_only() -> None:
    ledger = ResumeLedger()
    ledger.record("k", "s", [_user("secret text")])
    count, digest = ledger.get("k", "s") or (0, "")
    assert count == 1
    assert "secret" not in digest


def test_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_P_BRIDGE_RESUME_DELTA", raising=False)
    assert is_resume_delta_enabled() is True
    for off in ("0", "off", "False", "no"):
        monkeypatch.setenv("CLAUDE_P_BRIDGE_RESUME_DELTA", off)
        assert is_resume_delta_enabled() is False
    monkeypatch.setenv("CLAUDE_P_BRIDGE_RESUME_DELTA", "1")
    assert is_resume_delta_enabled() is True
    assert is_resume_delta_enabled({"CLAUDE_P_BRIDGE_RESUME_DELTA": "off"}) is False
    monkeypatch.setenv("CLAUDE_P_BRIDGE_RESUME_DELTA", "0")
    disabled_ledger = ResumeLedger()
    _ = _run([_user("u1"), _asst("a1"), _user("u2")], SessionMode.RESUME, disabled_ledger, "s-off")
    assert disabled_ledger.get("k", "s-off") is None
    out = _run([_user("u1"), _asst("a1"), _user("u2")], SessionMode.RESUME, disabled_ledger, "s-off")
    assert out.prompt == "u1|a1|u2"
    assert out.session_plan == SessionPlan(SessionMode.RESUME, "s-off")
