"""Cross-item XML tool_call guard policy and structured drop telemetry."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from core.stdio_resident.gateway_policy import resolve_live_flag_state

STRICT_CROSS_ITEM_GUARD_ENV: Final[str] = "BRIDGE_CODEX_STRICT_CROSS_ITEM_GUARD_ENABLED"
_UNSAFE_SEED_CHARS: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9_-]+")

DropReason = Literal[
    "legacy_close_block",
    "cross_item_glue",
    "single_item_repair_disagreement",
]


@dataclass(frozen=True, slots=True)
class CrossItemGuardDecision:
    """Decision on whether fallback XML tool_call parsing must be blocked."""

    blocked: bool
    drop_reason: DropReason | None


def read_strict_cross_item_guard_flag(
    env: Mapping[str, str] | None = None,
    *,
    dynamic_config_reader: Callable[[], Mapping[str, object] | None] | None = None,
) -> bool:
    """Read strict cross-item guard flag (dynamic_config > env > False)."""
    enabled, _source = resolve_live_flag_state(
        STRICT_CROSS_ITEM_GUARD_ENV,
        dynamic_config_reader=dynamic_config_reader,
        environ=env,
    )
    return enabled is True


def sanitize_seed_token(turn_seed: str) -> str:
    """Keep only [A-Za-z0-9_-], truncate to 8 chars, or return 'unknown'."""
    cleaned = _UNSAFE_SEED_CHARS.sub("", turn_seed)[:8]
    return cleaned or "unknown"


def scan_tag_tail(tail: str, chunk: str, marker: str, seen: bool) -> tuple[bool, str]:
    """Detect marker across chunk boundaries and retain a bounded overlap tail."""
    combined = tail + chunk
    return (seen or marker in combined), combined[-len(marker) :]


def evaluate_cross_item_guard(
    *,
    strict_guard: bool,
    saw_item_close: bool,
    multiple_items_seen: bool,
    saw_post_close_content: bool,
    saw_tc: bool,
    has_fallback_candidates: bool = False,
    saw_invoke_only: bool = False,
) -> CrossItemGuardDecision:
    """Evaluate legacy or strict cross-item XML glue guard."""
    if saw_invoke_only and not saw_tc:
        return CrossItemGuardDecision(blocked=False, drop_reason=None)
    if not strict_guard:
        blocked = (saw_item_close or multiple_items_seen) and saw_tc
        return CrossItemGuardDecision(
            blocked=blocked,
            drop_reason="legacy_close_block" if blocked else None,
        )
    blocked = (multiple_items_seen or saw_post_close_content) and (
        saw_tc or has_fallback_candidates
    )
    return CrossItemGuardDecision(
        blocked=blocked,
        drop_reason="cross_item_glue" if blocked else None,
    )


def emit_xml_tag_dropped(
    log: logging.Logger,
    *,
    drop_reason: DropReason,
    strict_guard: bool,
    multiple_items_seen: bool,
    saw_post_close_content: bool,
    turn_seed: str,
    candidate_count: int = 0,
) -> None:
    """Emit a single-line structured log event without XML or tool arguments."""
    log.info(
        "xml_tag_dropped drop_reason=%s strict_guard=%s multiple_items=%s post_close=%s seed=%s candidates=%d",
        drop_reason,
        strict_guard,
        multiple_items_seen,
        saw_post_close_content,
        sanitize_seed_token(turn_seed),
        candidate_count,
    )


def log_cross_item_drop(
    log: logging.Logger,
    decision: CrossItemGuardDecision,
    *,
    emit: bool,
    already_emitted: bool,
    strict_guard: bool,
    multiple_items_seen: bool,
    saw_post_close_content: bool,
    turn_seed: str,
    candidate_count: int,
) -> bool:
    """Emit drop telemetry once when blocked with candidates; return emitted flag."""
    if (
        not emit
        or already_emitted
        or not decision.blocked
        or decision.drop_reason is None
        or candidate_count <= 0
    ):
        return already_emitted
    emit_xml_tag_dropped(
        log,
        drop_reason=decision.drop_reason,
        strict_guard=strict_guard,
        multiple_items_seen=multiple_items_seen,
        saw_post_close_content=saw_post_close_content,
        turn_seed=turn_seed,
        candidate_count=candidate_count,
    )
    return True
