"""Тонкий мост `_run_routes` ↔ чистая политика `core.key_failover_policy` (T-08: AD-008, QA-004, VER-008).

Модуль без I/O: строит `KeyFailoverWalk` для порядка маршрутов и переводит исключение попытки
в вердикт о списании retry-токена. Key-scoped отказы (401/402/403/429) токен не тратят,
всё остальное (502/503/504, транспортные и pre-send ошибки) трактуется как transient.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from core.key_failover_policy import KEY_SCOPED_STATUSES, TRANSIENT_STATUSES, KeyFailoverWalk

# Нижняя граница лимита transient-отказов, которую требует `KeyFailoverWalk` (int >= 1).
MIN_TRANSIENT_LIMIT = 1
# Статус-представитель transient-класса для отказов без key-scoped статуса (выводится из SSOT политики).
TRANSIENT_PROXY_STATUS = min(TRANSIENT_STATUSES)


def build_failover_walk(order: Iterable[str], config: Any) -> KeyFailoverWalk:
    """Строит обход пула: потолок = `max(config.max_attempts, число уникальных слотов)`."""
    limit = max(int(config.max_attempts), MIN_TRANSIENT_LIMIT)
    return KeyFailoverWalk(order, transient_limit=limit)


def failure_status(error: BaseException) -> int:
    """Статус отказа для политики: key-scoped сохраняется, прочее считается transient."""
    status = getattr(error, "status_code", None)
    if type(status) is int and status in KEY_SCOPED_STATUSES:
        return status
    return TRANSIENT_PROXY_STATUS


def record_route_failure(walk: KeyFailoverWalk, slot: str, error: BaseException) -> bool:
    """Фиксирует отказ слота; True, если следующая попытка обязана списать retry-токен."""
    return walk.record_failure(slot, failure_status(error)).spends_retry_token
