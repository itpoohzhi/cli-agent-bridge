"""Локальные отказы пула до отправки запроса провайдеру."""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from typing import Final, Literal

from core.failover_config import FailoverBudgets
from core.route_attempts import RouteRefusal
from core.routing_contract import PreSendTransientError

type _PoolRefusalCode = Literal["pool_capacity_unavailable", "route_unavailable"]

_MIN_RETRY_AFTER_S: Final = 1
_REFUSAL_BODIES: Final[dict[_PoolRefusalCode, bytes]] = {
    "pool_capacity_unavailable": (
        b'{"error":{"type":"pool_capacity_unavailable","code":"pool_capacity_unavailable",'
        b'"message":"Subscription pool capacity is temporarily unavailable."}}'
    ),
    "route_unavailable": (
        b'{"error":{"type":"route_unavailable","code":"route_unavailable",'
        b'"message":"The requested route is temporarily unavailable."}}'
    ),
}


class PoolCapacityRefusal(RouteRefusal):
    """Доверенный отказ локального допуска без штрафа провайдеру."""

    sq_outcome_eligible: bool = False
    cb_counts: bool = False
    precommit_proven: bool = True
    local_trusted: bool = True

    def __init__(
        self,
        retry_after_s: int,
        *,
        status_code: int = 503,
        error_code: _PoolRefusalCode = "pool_capacity_unavailable",
    ) -> None:
        self.error_code: str = error_code
        body = _REFUSAL_BODIES[error_code]
        headers = (
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Retry-After", str(max(_MIN_RETRY_AFTER_S, retry_after_s))),
        )
        super().__init__(status_code, headers, body)


class PoolSocketTransientError(PreSendTransientError):
    """Сбой транспорта lease.sock до отправки запроса провайдеру.

    Ответ пула об исчерпанной ёмкости представлен PoolCapacityRefusal.
    """

    def __init__(self) -> None:
        super().__init__("subscription pool socket transport failed")


def compute_retry_after_s(
    base_s: float,
    budgets: FailoverBudgets,
    *,
    rng: Callable[[], float] | None = None,
) -> int:
    """Применяет симметричный джиттер по выборке из [0, 1] и округляет вверх."""
    if not math.isfinite(base_s) or base_s <= 0:
        return _MIN_RETRY_AFTER_S
    jitter_pct = budgets.retry_after_jitter_pct
    if not math.isfinite(jitter_pct) or jitter_pct == 0:
        return math.ceil(base_s)
    unit = random.random() if rng is None else rng()
    if not math.isfinite(unit):
        return math.ceil(base_s)
    unit = min(1.0, max(0.0, unit))
    delay_s = base_s * (1.0 + (2.0 * unit - 1.0) * jitter_pct)
    if not math.isfinite(delay_s):
        delay_s = base_s
    return max(_MIN_RETRY_AFTER_S, math.ceil(delay_s))


def build_pool_capacity_refusal(
    reason: str,
    base_retry_after_s: float,
    budgets: FailoverBudgets,
    *,
    status_code: int = 503,
) -> PoolCapacityRefusal:
    """Преобразует причину в фиксированный публичный код без деталей пула."""
    code = (
        "route_unavailable"
        if reason == "route_unavailable"
        else "pool_capacity_unavailable"
    )
    return PoolCapacityRefusal(
        compute_retry_after_s(base_retry_after_s, budgets),
        status_code=status_code,
        error_code=code,
    )
