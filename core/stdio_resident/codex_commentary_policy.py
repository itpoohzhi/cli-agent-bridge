"""Политика завершения хода Codex по фазе сообщения."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Final, Literal, Protocol, cast

COMMENTARY_POLICY_ENV: Final[str] = "BRIDGE_CODEX_COMMENTARY_POLICY_MODE"
CommentaryMode = Literal["off", "shadow", "enforce"]
CommentaryAction = Literal["stop", "shadow_flag", "continue_once"]

COMMENTARY_NO_STOP_DIRECTIVE: Final[str] = (
    "If the task is still unresolved, do not end the turn with a progress update. "
    "Call an external tool or give the user a final answer."
)
_VETO_MARKERS: Final = (
    "/planmode approve",
    "awaiting plan approval",
    "plan mode stays on",
    "нужен апрув",
    "подтвердите, пожалуйста",
    "what do you want",
)


@dataclass(frozen=True, slots=True)
class CommentaryDecision:
    action: CommentaryAction
    reason: str
    next_continuations: int
    should_continue: bool


class _CommentaryEvaluator(Protocol):
    def __call__(
        self,
        *,
        last_phase: str | None,
        tool_calls_count: int,
        continuations_used: int,
        text: str = "",
        max_continuations: int = 1,
    ) -> CommentaryDecision: ...


def read_commentary_mode(env: Mapping[str, str] | None = None) -> CommentaryMode:
    source = os.environ if env is None else env
    mode = source.get(COMMENTARY_POLICY_ENV, "off").strip().lower()
    if mode == "shadow" or mode == "enforce":
        return mode
    return "off"


def resolve_developer_instructions(
    base: str, env: Mapping[str, str] | None = None
) -> str:
    if read_commentary_mode(env) == "off":
        return base
    return f"{base} {COMMENTARY_NO_STOP_DIRECTIVE}"


def extract_agent_message_phase(
    method: str, params: Mapping[str, object] | None
) -> str | None:
    if method != "item/completed" or params is None:
        return None
    raw_item = params.get("item")
    if not isinstance(raw_item, Mapping):
        return None
    item = cast(Mapping[str, object], raw_item)
    if item.get("type") != "agentMessage":
        return None
    phase = item.get("phase")
    return phase if isinstance(phase, str) and phase else None


def is_approval_or_question_veto(text: str) -> bool:
    normalized = text.casefold()
    return any(marker in normalized for marker in _VETO_MARKERS)


def evaluate_commentary_turn_end(
    *,
    mode: CommentaryMode,
    last_phase: str | None,
    tool_calls_count: int,
    continuations_used: int,
    text: str = "",
    max_continuations: int = 1,
) -> CommentaryDecision:
    if mode not in ("shadow", "enforce"):
        return CommentaryDecision("stop", "mode_off", continuations_used, False)
    if tool_calls_count > 0:
        return CommentaryDecision("stop", "has_tool_calls", continuations_used, False)
    if last_phase != "commentary":
        return CommentaryDecision("stop", "not_commentary", continuations_used, False)
    if is_approval_or_question_veto(text):
        return CommentaryDecision(
            "stop", "approval_or_question_veto", continuations_used, False
        )
    if continuations_used >= max_continuations:
        return CommentaryDecision(
            "stop", "continuation_cap_reached", continuations_used, False
        )
    if mode == "shadow":
        return CommentaryDecision(
            "shadow_flag", "commentary_only_incomplete", continuations_used, False
        )
    return CommentaryDecision(
        "continue_once", "commentary_only_incomplete", continuations_used + 1, True
    )


def select_commentary_evaluator(
    env: Mapping[str, str] | None = None,
) -> _CommentaryEvaluator | None:
    """Фиксирует режим до разбора кадров текущего хода."""
    mode = read_commentary_mode(env)
    if mode == "off":
        return None
    return partial(evaluate_commentary_turn_end, mode=mode)
