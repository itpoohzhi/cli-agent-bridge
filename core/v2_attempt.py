"""Чистые контракты результатов, повторов и владения слотами попыток."""

from __future__ import annotations

from enum import Enum
from types import TracebackType

from core.turn_terminal_facts import TurnTerminalFacts


class DeliveryState(Enum):
    """Степень определённости доставки запроса исполнителю."""

    NOT_SENT = "not_sent"
    MAYBE_SENT = "maybe_sent"
    RESPONSE_STARTED = "response_started"
    REJECTED_BEFORE_EXECUTION = "rejected_before_execution"


class BridgeResult(Enum):
    """Терминальный результат хода, включая пустой ответ и отмену."""

    SUCCESS = "success"
    EMPTY_RESULT = "empty_result"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptFsm:
    """Разрешает повтор до доставки или после доказанного отказа исполнения."""

    @staticmethod
    def decide_retry(
        delivery: DeliveryState,
        attempt_index: int,
        max_attempts: int = 2,
        remaining_budget_s: float = 1.0,
    ) -> bool:
        """Проверяет безопасность повтора и остаток выделенных ресурсов."""
        return (
            delivery
            in {DeliveryState.NOT_SENT, DeliveryState.REJECTED_BEFORE_EXECUTION}
            and attempt_index < max_attempts
            and remaining_budget_s > 0
        )


def classify_turn_result(
    *, has_text: bool, has_reasoning: bool, has_tool_calls: bool, has_error: bool
) -> BridgeResult:
    """Считает ошибку приоритетной, а любой полезный канал успешным."""
    if has_error:
        return BridgeResult.FAILED
    if has_text or has_reasoning or has_tool_calls:
        return BridgeResult.SUCCESS
    return BridgeResult.EMPTY_RESULT


def classify_turn_terminal_result(
    facts: TurnTerminalFacts, *, has_error: bool = False
) -> BridgeResult:
    """Адаптирует W1 ``TurnTerminalFacts`` к тому же контракту ``BridgeResult``.

    Ошибка исполнения приоритетна; успех требует useful_output_seen.
    Reasoning-only без полезного ответа остаётся EMPTY_RESULT. Неизвестный
    полезный исход учитывается как текст для совместимости будущих исходов.
    """
    has_tool_calls = facts.useful_output_seen and facts.outcome == "success_tool_only"
    has_text = facts.useful_output_seen and facts.outcome == "success"
    has_reasoning = facts.useful_output_seen and facts.outcome in (
        "reasoning_only_no_answer", "reasoning_budget_exhausted"
    )
    if facts.useful_output_seen and not (has_tool_calls or has_text or has_reasoning):
        has_text = True
    return classify_turn_result(
        has_text=has_text,
        has_reasoning=has_reasoning,
        has_tool_calls=has_tool_calls,
        has_error=has_error,
    )


class SlotTracker:
    """Отслеживает захваты слотов; контекст освобождает слот даже при отмене."""

    active_slots: int

    def __init__(self) -> None:
        self.active_slots = 0

    @property
    def leaked_total(self) -> int:
        """Число неосвобождённых захватов на момент проверки после завершения."""
        return self.active_slots

    def acquire(self) -> None:
        """Регистрирует захват, которому должен соответствовать release."""
        self.active_slots += 1

    def release(self) -> None:
        """Освобождает захват, отклоняя несбалансированное освобождение."""
        if self.active_slots == 0:
            raise RuntimeError("Нет активного слота для освобождения")
        self.active_slots -= 1

    def __enter__(self) -> SlotTracker:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()
