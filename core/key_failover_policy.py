"""Чистая политика обхода пула ключей (T-08: AD-008, QA-004, VER-008).

Модуль без I/O: не обращается к `RetryTokenBucket` и `RouteCircuitBreaker`. Вызывающий
код сам передаёт предикаты `is_denied` / `is_circuit_open` и сам списывает retry-токены
по вердикту `FailureVerdict.spends_retry_token`.

Инварианты обхода:

* каждый уникальный слот выдаётся не более одного раза;
* пропуск слота по политике или открытому контуру не расходует `attempts` и потолок;
* потолок попыток = `max(transient_limit, размер_пула)`;
* transient-отказов не больше `transient_limit`;
* key-scoped отказы (401/402/403/429) не тратят retry-токен.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

KEY_SCOPED_STATUSES = frozenset({401, 402, 403, 429})
TRANSIENT_STATUSES = frozenset({502, 503, 504})

FailureKind = Literal["key_scoped", "transient", "other"]


def _require_transient_limit(transient_limit: object) -> int:
    """Fail-closed проверка лимита transient-отказов: строго int >= 1 (bool не допускается)."""
    if type(transient_limit) is not int or transient_limit < 1:
        raise ValueError(f"transient_limit must be an int >= 1, got {transient_limit!r}")
    return transient_limit


def _require_pool_size(pool_size: object) -> int:
    """Fail-closed проверка размера пула: строго int >= 0 (bool не допускается)."""
    if type(pool_size) is not int or pool_size < 0:
        raise ValueError(f"pool_size must be an int >= 0, got {pool_size!r}")
    return pool_size


def ceiling_for(transient_limit: int, pool_size: int) -> int:
    """Потолок попыток обхода: `max(transient_limit, pool_size)`."""
    limit = _require_transient_limit(transient_limit)
    size = _require_pool_size(pool_size)
    return max(limit, size)


def classify_failure(status: int) -> FailureKind:
    """Классифицирует HTTP-статус отказа по области действия."""
    if status in KEY_SCOPED_STATUSES:
        return "key_scoped"
    if status in TRANSIENT_STATUSES:
        return "transient"
    return "other"


@dataclass(frozen=True, slots=True)
class FailureVerdict:
    """Вердикт по отказу: класс и необходимость списать retry-токен перед следующей попыткой."""

    kind: str
    spends_retry_token: bool


class KeyFailoverWalk:
    """Состояние одного обхода пула слотов (ключей) при failover."""

    def __init__(
        self,
        slots: Iterable[str],
        *,
        transient_limit: int,
        pool_size: int | None = None,
        is_denied: Callable[[str], bool] | None = None,
        is_circuit_open: Callable[[str], bool] | None = None,
    ) -> None:
        self._transient_limit = _require_transient_limit(transient_limit)
        self._slots: tuple[str, ...] = tuple(dict.fromkeys(slots))
        effective_pool = len(self._slots) if pool_size is None else pool_size
        self._ceiling = ceiling_for(self._transient_limit, effective_pool)
        self._is_denied = is_denied
        self._is_circuit_open = is_circuit_open
        self._cursor = 0
        self._attempts = 0
        self._transient_failures = 0
        self._failed: set[str] = set()
        self._done = False

    @property
    def ceiling(self) -> int:
        """Потолок попыток обхода."""
        return self._ceiling

    @property
    def attempts(self) -> int:
        """Число зафиксированных неуспешных попыток."""
        return self._attempts

    @property
    def transient_failures(self) -> int:
        """Число transient-отказов (502/503/504)."""
        return self._transient_failures

    def _exhausted(self) -> bool:
        return (
            self._done
            or self._attempts >= self._ceiling
            or self._transient_failures >= self._transient_limit
        )

    def _skipped(self, slot: str) -> bool:
        if self._is_denied is not None and self._is_denied(slot):
            return True
        return self._is_circuit_open is not None and self._is_circuit_open(slot)

    def next_slot(self) -> str | None:
        """Следующий неиспользованный слот либо `None`, если обход завершён."""
        if self._exhausted():
            return None
        while self._cursor < len(self._slots):
            slot = self._slots[self._cursor]
            self._cursor += 1
            if not self._skipped(slot):
                return slot
        return None

    def record_failure(self, slot: str, status: int) -> FailureVerdict:
        """Фиксирует отказ слота и возвращает вердикт о списании retry-токена."""
        self._failed.add(slot)
        self._attempts += 1
        kind = classify_failure(status)
        spends = kind == "transient"
        if spends:
            self._transient_failures += 1
        return FailureVerdict(kind=kind, spends_retry_token=spends)

    def record_success(self, slot: str) -> None:
        """Успех слота завершает обход."""
        self._failed.discard(slot)
        self._done = True
