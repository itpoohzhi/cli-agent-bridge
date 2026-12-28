"""Канонический учёт токенов одного пользовательского хода быстрого пула."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from core.backend_adapter import TurnResult
from core.backend_routing_models import TurnEvent
from core.request_id import sanitize_trace_id, sanitize_upstream_request_id
from core.turn_usage import TurnUsage, UsageScope, UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator
from core.turn_usage_result import make_turn_result


def _token_count(value: object) -> str:
    """Отличает нулевой счётчик от отсутствующего значения."""
    return str(value) if type(value) is int else "null"


class PoolTurnUsageTracker:
    """Принимает исходные обновления драйвера до объединения legacy-счётчиков."""

    def __init__(self) -> None:
        # Не выводим в лог источник и причину отклонения из входного кадра.
        self._accumulator = UsageAccumulator(log_fn=lambda _: None)
        self._saw_session_counter = False
        self._usage_logged = False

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

    def usage_log_projection(
        self, *, req_id: str = "", lane: str = "fast_pool", ordinal: int | None = None
    ) -> dict[str, object] | None:
        """Возвращает безопасную проекцию не более одного раза за попытку."""
        if self._usage_logged:
            return None
        # Ранний вызов до получения счётчиков не расходует право на запись.
        if self.current is None and not self._saw_session_counter:
            return None
        projection = self.diagnostics_projection(req_id=req_id, lane=lane, ordinal=ordinal)
        self._usage_logged = True
        return projection

    def format_usage_log_line(
        self, *, req_id: str = "", lane: str = "fast_pool", ordinal: int | None = None
    ) -> str | None:
        """Формирует единственную строку расхода токенов за попытку."""
        fields = self.usage_log_projection(req_id=req_id, lane=lane, ordinal=ordinal)
        if fields is None:
            return None
        return (
            f"agy_pool_usage req_id={fields['req_id'] or '-'} lane={fields['lane'] or '-'} "
            f"input_tokens={_token_count(fields['input_tokens'])} "
            f"output_tokens={_token_count(fields['output_tokens'])} "
            f"cache_read_tokens={_token_count(fields['cache_read_tokens'])}"
        )
