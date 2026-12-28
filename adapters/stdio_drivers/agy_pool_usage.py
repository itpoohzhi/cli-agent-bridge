"""Канонический учёт токенов одного пользовательского хода быстрого пула."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from core.backend_adapter import TurnResult
from core.backend_routing_models import TurnEvent
from core.request_id import sanitize_trace_id, sanitize_upstream_request_id
from core.turn_usage import TurnUsage, UsageScope, UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator
from core.turn_usage_result import make_turn_result


class PoolTurnUsageTracker:
    """Принимает исходные обновления драйвера до объединения legacy-счётчиков."""

    def __init__(self) -> None:
        # Не выводим в лог источник и причину отклонения из входного кадра.
        self._accumulator = UsageAccumulator(log_fn=lambda _: None)
        self._saw_session_counter = False

    def observe(self, usage_update: UsageUpdate | None, *, is_synthetic: bool = False) -> None:
        if is_synthetic or usage_update is None:
            return
        _ = self._accumulator.observe(usage_update)
        if usage_update.scope is UsageScope.SESSION_COUNTER:
            self._saw_session_counter = True

    @property
    def current(self) -> TurnUsage | None:
        return self._accumulator.current

    def build_result(
        self,
        text: str,
        reasoning: str,
        *,
        tool_calls: Sequence[Mapping[str, object]] = (),
        events: Sequence[TurnEvent] = (),
    ) -> TurnResult:
        return make_turn_result(
            text, reasoning, self._accumulator.current, tool_calls=tool_calls, events=events
        )

    def diagnostics_projection(
        self, *, req_id: str = "", lane: str = "fast_pool", ordinal: int | None = None
    ) -> dict[str, object]:
        """Счётчики относятся только к ходу, даже при наличии итогов сессии."""
        usage = self.current
        scope = None
        if usage is not None:
            scope = UsageScope.TURN_SNAPSHOT.value
        elif self._saw_session_counter:
            scope = UsageScope.SESSION_COUNTER.value
        return {
            "presence": usage is not None,
            "scope": scope,
            "input_tokens": usage.prompt_tokens if usage is not None else None,
            "output_tokens": usage.completion_tokens if usage is not None else None,
            "cache_read_tokens": usage.cache_read_tokens if usage is not None else None,
            "cache_creation_tokens": usage.cache_creation_tokens if usage is not None else None,
            "reasoning_tokens": usage.reasoning_tokens if usage is not None else None,
            "req_id": sanitize_upstream_request_id(req_id),
            "lane": sanitize_trace_id(lane) or "",
            "ordinal": ordinal if type(ordinal) is int else None,
        }
