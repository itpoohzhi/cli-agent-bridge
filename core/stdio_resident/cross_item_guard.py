"""Cross-item XML tool_call guard policy and structured drop telemetry."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal

from core.stdio_resident.gateway_policy import resolve_live_flag_state

STRICT_CROSS_ITEM_GUARD_ENV: Final[str] = "BRIDGE_CODEX_STRICT_CROSS_ITEM_GUARD_ENABLED"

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


def evaluate_cross_item_guard(
    *,
    strict_guard: bool,
    saw_item_close: bool,
    multiple_items_seen: bool,
    saw_post_close_content: bool,
    saw_tc: bool,
    has_fallback_candidates: bool = False,
) -> CrossItemGuardDecision:
    """Evaluate legacy or strict cross-item XML glue guard."""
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
        turn_seed,
        candidate_count,
    )
