"""Чистый контракт локального противодавления без влияния на здоровье провайдера."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import Enum

from core.refusal_error_view import RefusalErrorView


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
    "admission_overloaded",
    "admission_queue_full",
    "admission_queue_timeout",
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


def is_trusted_local_backpressure(view: RefusalErrorView) -> bool:
    """Remote wire markers cannot assert local admission ownership."""
    return view.local_trusted and (
        view.scope == OutcomeScope.LOCAL_BACKPRESSURE.value
        or is_local_backpressure_reason(view.error_code)
        or is_local_backpressure_reason(view.error_message)
    )


def build_local_backpressure_refusal(
    upstream_code: str = "", retry_after_s: float | None = None,
) -> tuple[int, tuple[tuple[str, str], ...], bytes]:
    """Canonical public refusal for admission owned by this host."""
    policy = local_backpressure_policy()
    retry = max(1, math.ceil(retry_after_s)) if retry_after_s and math.isfinite(retry_after_s) and retry_after_s > 0 else policy.retry_after_s
    body = json.dumps({"error": {"type": policy.error_type, "code": policy.error_type,
        "message": "local admission capacity unavailable", "upstream_code": upstream_code,
        "retry_after_s": retry}}).encode()
    return policy.status_code, (("Content-Type", "application/json"), ("Retry-After", str(retry)),
        ("X-Bridge-Error-Scope", OutcomeScope.LOCAL_BACKPRESSURE.value), ("Content-Length", str(len(body)))), body
