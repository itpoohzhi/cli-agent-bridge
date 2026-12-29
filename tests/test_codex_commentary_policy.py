"""Контракт классификации завершившегося хода Codex."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from core.stdio_resident.codex_commentary_policy import (
    COMMENTARY_POLICY_ENV,
    CommentaryDecision,
    CommentaryMode,
    evaluate_commentary_turn_end,
    extract_agent_message_phase,
    is_approval_or_question_veto,
    read_commentary_mode,
    select_commentary_evaluator,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("off", "off"),
        (" SHADOW ", "shadow"),
        ("Enforce", "enforce"),
        ("typo", "off"),
        ("", "off"),
    ],
)
def test_read_commentary_mode(raw: str, expected: CommentaryMode) -> None:
    assert read_commentary_mode({COMMENTARY_POLICY_ENV: raw}) == expected


def test_default_and_explicit_empty_mapping_do_not_enable_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(COMMENTARY_POLICY_ENV, raising=False)
    assert read_commentary_mode() == "off"
    assert select_commentary_evaluator() is None
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, "enforce")
    assert read_commentary_mode({}) == "off"
    assert select_commentary_evaluator({COMMENTARY_POLICY_ENV: "off"}) is None
    assert select_commentary_evaluator({COMMENTARY_POLICY_ENV: "typo"}) is None


@pytest.mark.parametrize(
    "modes", [("enforce", "off", "shadow"), ("shadow", "off", "enforce")]
)
def test_selected_mode_is_isolated_across_turns(
    monkeypatch: pytest.MonkeyPatch, modes: tuple[CommentaryMode, ...]
) -> None:
    initial_mode, disabled_mode, next_mode = modes
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, initial_mode)
    selected = select_commentary_evaluator()
    assert selected is not None
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, disabled_mode)
    assert select_commentary_evaluator() is None
    monkeypatch.setenv(COMMENTARY_POLICY_ENV, next_mode)
    next_selected = select_commentary_evaluator()
    assert next_selected is not None
    assert selected(
        last_phase="commentary", tool_calls_count=0, continuations_used=0
    ).should_continue == (initial_mode == "enforce")
    assert next_selected(
        last_phase="commentary", tool_calls_count=0, continuations_used=0
    ).should_continue == (next_mode == "enforce")


@pytest.mark.parametrize(
    ("method", "params", "phase"),
    [
        (
            "item/completed",
            {"item": {"type": "agentMessage", "phase": "commentary"}},
            "commentary",
        ),
        (
            "item/completed",
            {"item": {"type": "agentMessage", "phase": "final_answer"}},
            "final_answer",
        ),
        (
            "item/started",
            {"item": {"type": "agentMessage", "phase": "commentary"}},
            None,
        ),
        (
            "item/completed",
            {"item": {"type": "reasoning", "phase": "commentary"}},
            None,
        ),
        ("item/completed", {"item": {"type": "agentMessage", "phase": ""}}, None),
        ("item/completed", {"item": {"type": "agentMessage", "phase": 42}}, None),
        ("item/completed", {"item": {"type": "agentMessage"}}, None),
        ("item/completed", {"item": "agentMessage"}, None),
        ("item/completed", None, None),
    ],
)
def test_extract_phase(
    method: str, params: Mapping[str, object] | None, phase: str | None
) -> None:
    assert extract_agent_message_phase(method, params) == phase


@pytest.mark.parametrize(
    "text",
    [
        "/planmode approve",
        "Awaiting plan approval.",
        "Plan mode stays on.",
        "Нужен апрув.",
        "Подтвердите, пожалуйста.",
        "What do you want to do?",
        "Можно применить изменения?",
        "Should I proceed?",
        "Хотите, чтобы я продолжил?",
        "Можно применить изменения.",
        "Хотите, чтобы я продолжил.",
        "Should I proceed.",
        "Нужно подтверждение владельца.",
        "Подтвердите изменения.",
        "Жду апрув.",
        "Какой файл проверить?  \n\t",
    ],
)
def test_approval_and_question_markers_veto_commentary(text: str) -> None:
    assert is_approval_or_question_veto(text)
    assert evaluate_commentary_turn_end(
        mode="enforce",
        last_phase="commentary",
        tool_calls_count=0,
        continuations_used=0,
        text=text,
    ) == CommentaryDecision("stop", "approval_or_question_veto", 0, False)


@pytest.mark.parametrize(
    ("mode", "phase", "calls", "used", "expected"),
    [
        ("off", "commentary", 0, 0, CommentaryDecision("stop", "mode_off", 0, False)),
        (
            "shadow",
            "commentary",
            0,
            0,
            CommentaryDecision("shadow_flag", "commentary_only_incomplete", 0, False),
        ),
        (
            "enforce",
            "commentary",
            0,
            0,
            CommentaryDecision("continue_once", "commentary_only_incomplete", 1, True),
        ),
        (
            "enforce",
            "commentary",
            0,
            1,
            CommentaryDecision("stop", "continuation_cap_reached", 1, False),
        ),
        (
            "enforce",
            "final_answer",
            0,
            0,
            CommentaryDecision("stop", "not_commentary", 0, False),
        ),
        ("enforce", None, 0, 0, CommentaryDecision("stop", "not_commentary", 0, False)),
        (
            "enforce",
            "commentary",
            2,
            0,
            CommentaryDecision("stop", "has_tool_calls", 0, False),
        ),
    ],
)
def test_decision(
    mode: CommentaryMode,
    phase: str | None,
    calls: int,
    used: int,
    expected: CommentaryDecision,
) -> None:
    assert (
        evaluate_commentary_turn_end(
            mode=mode,
            last_phase=phase,
            tool_calls_count=calls,
            continuations_used=used,
            max_continuations=1,
        )
        == expected
    )


def test_veto_ignores_approval_marker_before_the_tail() -> None:
    text = "Awaiting plan approval. " + "Продолжаю проверку файлов. " * 500
    assert len(text.encode("utf-8")) > 10 * 1024
    assert not is_approval_or_question_veto(text)


def test_caller_cannot_raise_continuation_cap() -> None:
    assert evaluate_commentary_turn_end(
        mode="enforce", last_phase="commentary", tool_calls_count=0,
        continuations_used=1, max_continuations=5,
    ) == CommentaryDecision("stop", "continuation_cap_reached", 1, False)


# Пять кейсов из Stage 1 Dual Proof PoC, включая два наблюдавшихся ранних завершения.
@pytest.mark.parametrize(
    ("text", "phase", "calls", "expected"),
    [
        pytest.param(
            "Пока продолжаю только аудит... This attempt ended before I could finish.",
            "commentary",
            0,
            True,
            id="oc_ses_d443_seq250",
        ),
        pytest.param(
            "Продолжаю причинный разбор и проверю оставшиеся файлы.",
            "commentary",
            0,
            True,
            id="causal_v3_astra_t7",
        ),
        pytest.param(
            "Awaiting plan approval. Выполните /planmode approve, чтобы продолжить.",
            "final_answer",
            0,
            False,
            id="hermes_approval_q",
        ),
        pytest.param(
            "Анализ завершён. Первопричина в трёх слоях; прикладываю отчёт.",
            "final_answer",
            0,
            False,
            id="final_answer_ok",
        ),
        pytest.param("", "commentary", 4, False, id="tool_call_turn"),
    ],
)
def test_incident_corpus(text: str, phase: str, calls: int, expected: bool) -> None:
    decision = evaluate_commentary_turn_end(
        mode="enforce",
        last_phase=phase,
        tool_calls_count=calls,
        continuations_used=0,
        text=text,
    )
    assert decision.should_continue is expected
