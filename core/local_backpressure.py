"""Чистый контракт локального противодавления без влияния на здоровье провайдера."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum


class OutcomeScope(str, Enum):
    """Область влияния результата запроса."""

    LOCAL_BACKPRESSURE = "local_backpressure"
    UPSTREAM_HEALTH = "upstream_health"


@dataclass(frozen=True, slots=True)
class LocalBackpressurePolicy:
    """Параметры ответа при локальном отказе допуска."""

    status_code: int = 503
    error_type: str = "admission_backpressure"
    retry_after_s: int = 5
    penalty_allowed: bool = False


LOCAL_BACKPRESSURE_TOKENS: tuple[str, ...] = (
    "admission_backpressure",
    "slot_lease_timeout",
    "slot_wait_queue_full",
    "timed out waiting for a provider admission permit",
    "timed out waiting for a resident process slot",
)
RETRY_AFTER_MIN_SECONDS: int = 1
RETRY_AFTER_MAX_SECONDS: int = 15


def is_local_backpressure_reason(reason: str | None) -> bool:
    """Распознаёт только подтверждённые маркеры локального отказа допуска."""
    normalized = reason.strip().lower() if isinstance(reason, str) else ""
    return bool(normalized) and any(
        token in normalized for token in LOCAL_BACKPRESSURE_TOKENS
    )


def is_local_backpressure_exception(exc: BaseException | None) -> bool:
    """Распознаёт исключение по иерархии классов или тексту без импорта пула."""
    if exc is None:
        return False
    return any(
        cls.__name__ == "SlotLeaseTimeoutError" for cls in type(exc).__mro__
    ) or is_local_backpressure_reason(str(exc))


def classify_outcome_scope(
    reason: str | None = None, exc: BaseException | None = None,
) -> OutcomeScope:
    """Отделяет локальную перегрузку от результатов здоровья провайдера."""
    if is_local_backpressure_exception(exc) or is_local_backpressure_reason(reason):
        return OutcomeScope.LOCAL_BACKPRESSURE
    return OutcomeScope.UPSTREAM_HEALTH


def retry_after_seconds(jitter_unit: float = 0.5) -> int:
    """Детерминированно отображает нормализованный джиттер в интервал повтора."""
    unit = min(1.0, max(0.0, jitter_unit)) if math.isfinite(jitter_unit) else 0.5
    span = RETRY_AFTER_MAX_SECONDS - RETRY_AFTER_MIN_SECONDS
    return RETRY_AFTER_MIN_SECONDS + int(unit * span)


def local_backpressure_policy(jitter_unit: float = 0.5) -> LocalBackpressurePolicy:
    """Возвращает неизменяемую политику без штрафа провайдеру."""
    return LocalBackpressurePolicy(retry_after_s=retry_after_seconds(jitter_unit))
