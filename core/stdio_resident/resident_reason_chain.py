"""Pure L1 reason chain for resident turns: a primary cause plus ordered context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.turn_outcome_contract import TurnOutcomeKind

__all__ = [
    "ReasonChain",
    "build_frame_reason_chain",
    "classify_empty_turn_reason",
    "classify_release_retire_reason",
    "is_chunking_allowed",
]

_REASON_OK: Final[str] = "ok"
_REASON_PROMPT_REWRITTEN: Final[str] = "prompt_rewritten"
_REASON_CHUNKING_GUARD: Final[str] = "chunking_hard_guard_off"
_REASON_NO_CHECKPOINT: Final[str] = "no_checkpoint"
_REASON_THINKING_ONLY: Final[str] = "thinking_only_output"
_REASON_EMPTY: Final[str] = "empty_output"

_INFRA_FRAME_REASONS: Final[frozenset[str]] = frozenset(
    {"frame_oversize", "delta_frame_oversize", _REASON_PROMPT_REWRITTEN}
)
_LIFECYCLE_TEARDOWN_REASONS: Final[frozenset[str]] = frozenset(
    {"draining", "disabled", "not_owned", "ownership_lost", "cancelled", "disconnected"}
)


@dataclass(frozen=True, slots=True)
class ReasonChain:
    """Immutable primary reason with deduplicated secondary reasons."""

    primary: str
    secondary: tuple[str, ...] = ()
    outcome_kind: TurnOutcomeKind = "ok"
    chunking_allowed: bool = False

    def to_log_fields(self) -> dict[str, object]:
        """Return the allowlisted, JSON-friendly log fields."""
        return {
            "primary_reason": self.primary,
            "secondary_reasons": list(self.secondary),
            "outcome_kind": self.outcome_kind,
            "chunking_allowed": self.chunking_allowed,
        }


def _append_unique(primary: str, secondary: tuple[str, ...], reason: str) -> tuple[str, ...]:
    """Append ``reason`` unless the chain already carries it."""
    if reason == primary or reason in secondary:
        return secondary
    return (*secondary, reason)


def is_chunking_allowed(requested: bool = False, *, hard_disabled: bool = True) -> bool:
    """Fail closed: a request never overrides the hard-disable policy (P-06)."""
    return requested and not hard_disabled


def build_frame_reason_chain(
    primary: str,
    *,
    hidden_prompt_rewritten: bool = False,
    chunking_requested: bool = False,
    chunking_hard_disabled: bool = True,
) -> ReasonChain:
    """Build a frame-level chain without ever overwriting ``primary``."""
    chunking_allowed = is_chunking_allowed(
        chunking_requested, hard_disabled=chunking_hard_disabled
    )
    secondary: tuple[str, ...] = ()
    if hidden_prompt_rewritten:
        secondary = _append_unique(primary, secondary, _REASON_PROMPT_REWRITTEN)
    if chunking_requested and not chunking_allowed:
        secondary = _append_unique(primary, secondary, _REASON_CHUNKING_GUARD)
    outcome: TurnOutcomeKind = "infra_error" if primary in _INFRA_FRAME_REASONS else "ok"
    return ReasonChain(
        primary=primary,
        secondary=secondary,
        outcome_kind=outcome,
        chunking_allowed=chunking_allowed,
    )


def classify_empty_turn_reason(
    *,
    text: str,
    reasoning: str,
    tool_calls_count: int,
    has_checkpoint: bool,
) -> ReasonChain:
    """Classify a finished turn as ok, thinking-only or empty."""
    if tool_calls_count > 0 or text.strip():
        return ReasonChain(primary=_REASON_OK, outcome_kind="ok")
    secondary: tuple[str, ...] = () if has_checkpoint else (_REASON_NO_CHECKPOINT,)
    if reasoning.strip():
        return ReasonChain(
            primary=_REASON_THINKING_ONLY,
            secondary=secondary,
            outcome_kind="thinking_only",
        )
    return ReasonChain(primary=_REASON_EMPTY, secondary=secondary, outcome_kind="empty")


def classify_release_retire_reason(
    *,
    has_checkpoint: bool,
    text: str,
    reasoning: str,
    tool_calls_count: int,
    fallback_reason: str = "release_retire",
) -> ReasonChain:
    """Explain a release/retire, preserving lifecycle teardown precedence."""
    if not has_checkpoint:
        chain = classify_empty_turn_reason(
            text=text,
            reasoning=reasoning,
            tool_calls_count=tool_calls_count,
            has_checkpoint=has_checkpoint,
        )
        if chain.primary != _REASON_OK:
            if fallback_reason in _LIFECYCLE_TEARDOWN_REASONS:
                secondary = _append_unique(fallback_reason, (), chain.primary)
                for reason in chain.secondary:
                    secondary = _append_unique(fallback_reason, secondary, reason)
                return ReasonChain(
                    primary=fallback_reason,
                    secondary=secondary,
                    outcome_kind="infra_error",
                    chunking_allowed=chain.chunking_allowed,
                )
            return ReasonChain(
                primary=chain.primary,
                secondary=_append_unique(chain.primary, chain.secondary, fallback_reason),
                outcome_kind=chain.outcome_kind,
                chunking_allowed=chain.chunking_allowed,
            )
    return ReasonChain(primary=fallback_reason, outcome_kind="infra_error")
