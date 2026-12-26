from __future__ import annotations
# Per-turn take-last accumulator for canonical TurnUsage.

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Final

from core.agy_usage_export_v2 import (
    SessionCounterKey,
    SessionUsageTracker,
    UsageExportContext,
    UsageExportRecordV2,
    evaluate_agy_usage_v2,
    export_agy_usage_record_v2,
    is_agy_usage_v2_enabled,
)
from core.turn_usage import TurnUsage, UsageScope, UsageUpdate, normalize_usage_update

MAX_REJECTION_LOGS_PER_TURN: Final[int] = 4

_LOGGER = logging.getLogger(__name__)
_WITHOUT_BASELINE: Final[str] = "session_counter_without_baseline"
_SESSION_SUPPRESSION_REASONS: Final[frozenset[str]] = frozenset({
    _WITHOUT_BASELINE, "session_counter_reset", "session_counter_duplicate",
    "session_counter_baseline_updated", "session_counter_not_exportable",
})


def _default_log(message: str) -> None:
    _LOGGER.warning("%s", message)


def _add_opt(first: int | None, second: int | None) -> int | None:
    return second if first is None else (first if second is None else first + second)


def _add_turn_usage(prev: TurnUsage, delta: TurnUsage) -> TurnUsage:
    credits = (
        delta.total_credits
        if prev.total_credits is None
        else (prev.total_credits if delta.total_credits is None else prev.total_credits + delta.total_credits)
    )
    return TurnUsage(
        prev.prompt_tokens + delta.prompt_tokens,
        prev.completion_tokens + delta.completion_tokens,
        _add_opt(prev.cache_read_tokens, delta.cache_read_tokens),
        _add_opt(prev.cache_creation_tokens, delta.cache_creation_tokens),
        _add_opt(prev.reasoning_tokens, delta.reasoning_tokens),
        delta.source or prev.source,
        credits,
    )


def _invalid_counter_reason(update: UsageUpdate) -> str | None:
    if update.rejection_reason:
        return update.rejection_reason
    if type(update.input_tokens) is not int or type(update.output_tokens) is not int:
        return "invalid_counter_type"
    return "negative_counter" if update.input_tokens < 0 or update.output_tokens < 0 else None


class UsageAccumulator:
    """Per-turn take-last usage accumulator with bounded diagnostic logging."""

    def __init__(
        self,
        *,
        log_fn: Callable[[str], None] | None = None,
        v2_enabled: bool | None = None,
        session_key: SessionCounterKey | None = None,
        session_tracker: SessionUsageTracker | None = None,
    ) -> None:
        self._current: TurnUsage | None = None
        self._has_turn_snapshot: bool = False
        self._log_count = 0
        self._log_fn = log_fn or _default_log
        self._v2_enabled = (
            is_agy_usage_v2_enabled() if v2_enabled is None else v2_enabled
        )
        self._session_key = session_key
        self._session_tracker = session_tracker
        self._suppressed_session_frames = 0
        self._missing_reason: str | None = None

    @property
    def current(self) -> TurnUsage | None:
        """Latest valid TurnUsage observed in this turn, or None."""
        return self._current

    @property
    def rejection_log_count(self) -> int:
        """Number of diagnostic rejection and advisory messages emitted."""
        return self._log_count

    @property
    def suppressed_session_frames(self) -> int:
        """Number of AGY session frames that did not supply the turn usage."""
        return self._suppressed_session_frames

    @property
    def missing_reason(self) -> str | None:
        """Reason the most recent session frame could not supply turn usage."""
        return self._missing_reason

    def _emit_bounded(self, message: str) -> None:
        if self._log_count < MAX_REJECTION_LOGS_PER_TURN:
            self._log_count += 1
            self._log_fn(message)

    def record_rejection(self, source: str, reason: str) -> None:
        """Log a rejected usage frame within the per-turn log budget."""
        safe_src = source or "unknown"
        self._emit_bounded(f"usage_update_rejected source={safe_src} reason={reason}")

    def _suppress_session_frame(
        self, source: str, reason: str | None, *, update_missing: bool
    ) -> TurnUsage | None:
        self._suppressed_session_frames += 1
        if update_missing:
            self._missing_reason = reason
        if reason is not None and reason not in _SESSION_SUPPRESSION_REASONS:
            self.record_rejection(source, reason)
        return self._current

    def _observe_agy_session_counter(self, update: UsageUpdate) -> TurnUsage | None:
        usage: TurnUsage | None = None
        if self._session_tracker is not None:
            usage, reason = self._session_tracker.observe_session_counter(self._session_key, update)
        else:
            reason = _invalid_counter_reason(update) or _WITHOUT_BASELINE
        if self._has_turn_snapshot:
            return self._suppress_session_frame(
                update.source, None if usage is not None else reason, update_missing=False
            )
        if usage is not None:
            self._current = usage if self._current is None else _add_turn_usage(self._current, usage)
            self._missing_reason = None
            return self._current
        return self._suppress_session_frame(update.source, reason, update_missing=self._current is None)

    def observe(self, update: UsageUpdate | None) -> TurnUsage | None:
        """Observe an update and replace usage with each valid turn snapshot."""
        if update is None:
            return self._current
        if self._v2_enabled:
            if (
                update.source == "agy_stream_json"
                and update.scope is UsageScope.SESSION_COUNTER
            ):
                return self._observe_agy_session_counter(update)
            result = evaluate_agy_usage_v2(update)
        else:
            result = normalize_usage_update(update)

        usage = result.usage
        if usage is None:
            self.record_rejection(update.source, result.reason or "invalid")
            return self._current
        if result.advisory is not None:
            safe_src = update.source or "unknown"
            self._emit_bounded(
                f"usage_update_advisory source={safe_src} reason={result.advisory}"
            )
        return self.observe_turn_usage(usage)

    def observe_turn_usage(self, usage: TurnUsage | None) -> TurnUsage | None:
        """Replace current usage with an already validated snapshot."""
        if usage is not None:
            self._current = usage
            self._has_turn_snapshot = True
            self._missing_reason = None
        return self._current

    def export_v2(self, ctx: UsageExportContext | None = None) -> UsageExportRecordV2:
        """Export current usage with caller context and any missing reason."""
        context = ctx if ctx is not None else UsageExportContext()
        if not context.missing_reason and self._missing_reason is not None:
            context = replace(context, missing_reason=self._missing_reason)
        return export_agy_usage_record_v2(self._current, context)
