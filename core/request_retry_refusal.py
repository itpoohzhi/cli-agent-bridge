'''Отказ CB-guard с безопасным Retry-After для диспетчера повторов.'''
from __future__ import annotations

import math
from typing import Any

from core.route_attempts import RouteRefusal
from core.route_cb_guard import CBAttemptGuard
from core.route_failure_telemetry import ALL_ROUTES_OPEN_BODY


def _retry_after_seconds(raw: Any) -> int:
    '''Дробные секунды округляем вверх; `None`/нечисло/NaN/inf -> 1.'''
    try:
        return max(1, math.ceil(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return 1


def _blocked_refusal(guard: CBAttemptGuard, now: float) -> RouteRefusal:
    if guard.quota_refusal is not None:
        return guard.quota_refusal
    headers = (('Content-Type', 'application/json'),)
    retry_after = None
    if guard.route_cb is not None:
        # Защитное ограничение: гонка истечения cooldown не должна давать `Retry-After: 0`.
        retry_after = str(_retry_after_seconds(guard.route_cb.retry_after_s((guard.key,), now)))
        headers += (('Retry-After', retry_after),)
    error = RouteRefusal(503, headers, ALL_ROUTES_OPEN_BODY)
    error.error_code = 'all_routes_open'  # pyright: ignore[reportAttributeAccessIssue]
    error.retry_after = retry_after  # pyright: ignore[reportAttributeAccessIssue]
    return error
