"""Политика завершения хода Codex по фазе сообщения."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypedDict, cast

from core.stdio_resident.tool_pass import ItemXmlFramer, ToolPassError

if TYPE_CHECKING:
    from core.stdio_resident.protocol_driver import DecodedChunk

COMMENTARY_POLICY_ENV: Final[str] = "BRIDGE_CODEX_COMMENTARY_POLICY_MODE"
CommentaryMode = Literal["off", "shadow", "enforce"]
CommentaryAction = Literal["stop", "shadow_flag", "continue_once"]

COMMENTARY_NO_STOP_DIRECTIVE: Final[str] = (
    "If the task is still unresolved, do not end the turn with a progress update. "
    "Call an external tool or give the user a final answer."
)
logger = logging.getLogger(__name__)
_ALLOWED_LOG_PHASES: Final[frozenset[str]] = frozenset({"commentary", "final_answer", "analysis"})
_VETO_TAIL_CHARS: Final = 512
_VETO_MARKERS: Final = (
    "/planmode approve", "awaiting plan approval", "plan mode stays on",
    "можно применить", "хотите, чтобы", "should i proceed",
    "нужно подтверждение", "подтвердите", "апрув", "what do you want",
)


@dataclass(frozen=True, slots=True)
class CommentaryDecision:
    action: CommentaryAction
    reason: str
    next_continuations: int
    should_continue: bool


class _DecisionProvenance(TypedDict):
    action: CommentaryAction
    reason: str
    should_continue: bool
    continuations_used: int


class _CommentaryEvaluator(Protocol):
    def __call__(
        self, *, last_phase: str | None, tool_calls_count: int,
        continuations_used: int, text: str = "", max_continuations: int = 1,
    ) -> CommentaryDecision: ...


def read_commentary_mode(env: Mapping[str, str] | None = None) -> CommentaryMode:
    source = os.environ if env is None else env
    mode = source.get(COMMENTARY_POLICY_ENV, "off").strip().lower()
    return mode if mode in ("shadow", "enforce") else "off"


def resolve_developer_instructions(base: str, env: Mapping[str, str] | None = None) -> str:
    return f"{base} {COMMENTARY_NO_STOP_DIRECTIVE}" if read_commentary_mode(env) == "enforce" else base


def extract_agent_message_phase(method: str, params: Mapping[str, object] | None) -> str | None:
    if method != "item/completed" or params is None:
        return None
    item = _as_map(params.get("item"))
    if item.get("type") != "agentMessage":
        return None
    phase = item.get("phase")
    return phase if isinstance(phase, str) and phase else None


def extract_completed_agent_message_text(method: str, params: Mapping[str, object] | None) -> str:
    if method != "item/completed" or params is None:
        return ""
    item = _as_map(params.get("item"))
    if item.get("type") != "agentMessage":
        return ""
    text = item.get("text")
    return text if isinstance(text, str) and text else ""


def _safe_log_phase(phase: str | None) -> str:
    return "none" if phase is None else (phase if phase in _ALLOWED_LOG_PHASES else "unknown")


def is_approval_or_question_veto(text: str) -> bool:
    tail = text[-_VETO_TAIL_CHARS:].casefold()
    return tail.rstrip().endswith("?") or any(marker in tail for marker in _VETO_MARKERS)


def evaluate_commentary_turn_end(
    *, mode: CommentaryMode, last_phase: str | None, tool_calls_count: int,
    continuations_used: int, text: str = "", max_continuations: int = 1,
) -> CommentaryDecision:
    if mode not in ("shadow", "enforce"):
        return CommentaryDecision("stop", "mode_off", continuations_used, False)
    if tool_calls_count > 0:
        return CommentaryDecision("stop", "has_tool_calls", continuations_used, False)
    if last_phase != "commentary":
        return CommentaryDecision("stop", "not_commentary", continuations_used, False)
    if is_approval_or_question_veto(text):
        return CommentaryDecision("stop", "approval_or_question_veto", continuations_used, False)
    cap = min(max(0, max_continuations), 1)
    if continuations_used >= cap:
        return CommentaryDecision("stop", "continuation_cap_reached", continuations_used, False)
    if mode == "shadow":
        return CommentaryDecision("shadow_flag", "commentary_only_incomplete", continuations_used, False)
    return CommentaryDecision("continue_once", "commentary_only_incomplete", continuations_used + 1, True)


def select_commentary_evaluator(env: Mapping[str, str] | None = None) -> _CommentaryEvaluator | None:
    """Фиксирует режим до разбора кадров текущего хода."""
    mode = read_commentary_mode(env)
    return None if mode == "off" else partial(evaluate_commentary_turn_end, mode=mode)


@dataclass(slots=True)
class CommentaryTurnTracker:
    """Собирает факты только из кадров, принятых FSM текущего хода."""

    evaluator: _CommentaryEvaluator
    continuations_used: int = 0
    _phase: str | None = None
    _tail: str = ""
    _has_tool_calls: bool = False
    _framer: ItemXmlFramer = field(default_factory=ItemXmlFramer)

    def observe(self, chunk: DecodedChunk, *, phase: object, native_tool: bool) -> None:
        params = _as_map(chunk.raw.get("params"))
        provenance = _as_map(chunk.raw.get("_bridge_provenance"))
        item_id = str(provenance.get("item_id") or "")
        self._has_tool_calls |= bool(chunk.tool_calls) or native_tool
        if chunk.text:
            self._observe_text(item_id, chunk.text)
        if provenance.get("item_completed") is True:
            item = _as_map(params.get("item"))
            if item.get("type") == "agentMessage":
                self._phase = phase if isinstance(phase, str) else None
                if isinstance(text := item.get("text"), str) and text:
                    self._tail = ""
                    self._framer.close_item(item_id)
                    self._observe_text(item_id, text)
                if self._phase is not None:
                    chunk.raw["_bridge_provenance"] = {**provenance, "agent_message_phase": self._phase}
            self._framer.close_item(item_id)
        if chunk.is_terminal and _as_map(params.get("turn")).get("status") == "completed":
            self._record_decision(chunk)

    def _observe_text(self, item_id: str, text: str) -> None:
        self._tail = (self._tail + text[-_VETO_TAIL_CHARS:])[-_VETO_TAIL_CHARS:]
        if not self._has_tool_calls:
            try:
                self._has_tool_calls = bool(self._framer.feed(item_id, text))
            except ToolPassError:
                self._has_tool_calls = True

    def _record_decision(self, chunk: DecodedChunk) -> None:
        if self._has_tool_calls:
            return
        decision = self.evaluator(
            last_phase=self._phase, tool_calls_count=0,
            continuations_used=self.continuations_used, text=self._tail,
        )
        self.continuations_used = decision.next_continuations
        logger.info(
            "commentary_policy_decision action=%s reason=%s phase=%s should_continue=%s continuations_used=%d",
            decision.action, decision.reason, _safe_log_phase(self._phase),
            decision.should_continue, self.continuations_used,
        )
        provenance = _DecisionProvenance(
            action=decision.action, reason=decision.reason, should_continue=decision.should_continue,
            continuations_used=self.continuations_used,
        )
        chunk.raw["_bridge_provenance"] = {**_as_map(chunk.raw.get("_bridge_provenance")), "commentary_decision": provenance}


def _as_map(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}


def extract_commentary_decision(chunk: object) -> Mapping[str, object] | None:
    raw = getattr(chunk, "raw", None)
    prov = _as_map(raw.get("_bridge_provenance")) if isinstance(raw, Mapping) else {}
    decision = prov.get("commentary_decision")
    return cast(Mapping[str, object], decision) if isinstance(decision, Mapping) else None


def select_commentary_tracker(
    previous: CommentaryTurnTracker | None = None, *, is_continuation: bool = False,
) -> CommentaryTurnTracker | None:
    evaluator = select_commentary_evaluator()
    if evaluator is None:
        return None
    used = previous.continuations_used if (is_continuation and previous is not None) else 0
    return CommentaryTurnTracker(evaluator, used)
