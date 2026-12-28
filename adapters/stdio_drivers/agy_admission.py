"""Двухфазная разблокированная admission-координация для ResidentAgyPool."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
import threading
import time
from types import TracebackType
from typing import Final, Generic, Protocol, TypeVar, final

from core.agy_resident_home import PoolPolicy, compute_host_budget

__all__ = [
    "UNLOCKED_ADMIT_ENV", "AdmissionOutcome", "PendingAdmissionTable",
    "PendingReservation", "admit_slot_unlocked", "can_admit_slot",
    "compute_live_capacity", "is_aux_zero_tool", "is_unlocked_admit_enabled",
]

UNLOCKED_ADMIT_ENV: Final[str] = "BRIDGE_AGY_UNLOCKED_ADMIT_ENABLED"
_TRUTHY_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_T = TypeVar("_T")


class _LockProtocol(Protocol):
    """Структурный протокол блокировки, совместимый с RLock и Lock."""

    def __enter__(self) -> object: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None,
        exc_tb: TracebackType | None, /,
    ) -> bool | None: ...


def _parse_bool_flag(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in _TRUTHY_VALUES
    return False


def is_unlocked_admit_enabled(
    env: Mapping[str, str] | None = None, dynamic: Mapping[str, object] | None = None,
) -> bool:
    """Проверяет kill-switch двухфазного admission (по умолчанию False)."""
    source_env: Mapping[str, str] = os.environ if env is None else env
    raw_env = source_env.get(UNLOCKED_ADMIT_ENV)
    if raw_env is not None and raw_env.strip():
        return _parse_bool_flag(raw_env)
    if dynamic is not None:
        if UNLOCKED_ADMIT_ENV in dynamic:
            return _parse_bool_flag(dynamic[UNLOCKED_ADMIT_ENV])
        if "unlocked_admit_enabled" in dynamic:
            return _parse_bool_flag(dynamic["unlocked_admit_enabled"])
    return False


def compute_live_capacity(
    resident_count: int, standby_count: int, pending_count: int, reaping_count: int,
) -> int:
    """Считает суммарную занятую ёмкость по всем четырём состояниям слотов."""
    return (
        max(0, resident_count) + max(0, standby_count)
        + max(0, pending_count) + max(0, reaping_count)
    )


def can_admit_slot(
    policy: PoolPolicy, total_mb: int, free_pct: int, *,
    resident_count: int, standby_count: int, pending_count: int, reaping_count: int,
) -> bool:
    """Проверяет бюджет хоста с учётом resident, standby, pending и reaping."""
    live = compute_live_capacity(resident_count, standby_count, pending_count, reaping_count)
    return bool(compute_host_budget(policy, total_mb, free_pct, live).can_admit)


def is_aux_zero_tool(emulate_tools: bool) -> bool:
    """Возвращает True для вспомогательного режима без эмуляции инструментов."""
    return not emulate_tools


@dataclass(frozen=True, slots=True)
class PendingReservation:
    """Неизменяемая запись активной резервации слота."""

    slot_key: str
    reservation_epoch: int
    created_mono: float


@final
class PendingAdmissionTable:
    """Потокобезопасный координатор pending-резерваций с защитой по эпохе."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, PendingReservation] = {}
        self._epoch_seq: int = 0

    def try_reserve(
        self, slot_key: str, *, can_admit_fn: Callable[[int], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> tuple[PendingReservation | None, float]:
        """Атомарно резервирует ключ слота под коротким lock."""
        t0 = clock()
        with self._lock:
            now = clock()
            lock_wait_ms = max(0.0, (now - t0) * 1000.0)
            if slot_key in self._pending or not can_admit_fn(len(self._pending)):
                return None, lock_wait_ms
            self._epoch_seq += 1
            res = PendingReservation(slot_key, self._epoch_seq, now)
            self._pending[slot_key] = res
            return res, lock_wait_ms

    def verify_and_release(self, res: PendingReservation) -> bool:
        """Снимает резервацию только при совпадении reservation_epoch."""
        with self._lock:
            current = self._pending.get(res.slot_key)
            if current is None or current.reservation_epoch != res.reservation_epoch:
                return False
            del self._pending[res.slot_key]
            return True

    def release_stale(self, slot_key: str) -> None:
        """Безусловно очищает резервацию по ключу при отмене."""
        with self._lock:
            _ = self._pending.pop(slot_key, None)

    def count(self) -> int:
        """Возвращает текущее число pending-резерваций."""
        with self._lock:
            return len(self._pending)

    def has_key(self, slot_key: str) -> bool:
        """Проверяет наличие активной резервации для ключа слота."""
        with self._lock:
            return slot_key in self._pending


@dataclass(frozen=True, slots=True)
class AdmissionOutcome(Generic[_T]):
    """Результат двухфазной процедуры допуска и публикации слота."""

    slot: _T | None
    lock_wait_ms: float
    slot_prep_ms: float
    reason: str


def _try_reserve_with_budget(
    pending_table: PendingAdmissionTable, pool_lock: _LockProtocol, slot_key: str,
    is_admissible: Callable[[], bool], live_counts: Callable[[], tuple[int, int, int]],
    policy: PoolPolicy, total_mb: int, free_pct: int, clock: Callable[[], float],
) -> tuple[PendingReservation | None, float, str]:
    """Резервирует слот с перепроверкой состояния и ёмкости под коротким lock."""
    denial_reason = "busy_pending"
    pool_wait_ms = 0.0

    def _can_admit(pending_count: int) -> bool:
        nonlocal denial_reason, pool_wait_ms
        t0 = clock()
        with pool_lock:
            pool_wait_ms += max(0.0, (clock() - t0) * 1000.0)
            if not is_admissible():
                denial_reason = "not_admissible"
                return False
            resident, standby, reaping = live_counts()
        if not can_admit_slot(
            policy, total_mb, free_pct, resident_count=resident,
            standby_count=standby, pending_count=pending_count, reaping_count=reaping,
        ):
            denial_reason = "budget_denied"
            return False
        return True

    res, table_wait_ms = pending_table.try_reserve(slot_key, can_admit_fn=_can_admit, clock=clock)
    return res, table_wait_ms + pool_wait_ms, denial_reason


def _create_and_publish(
    pool_lock: _LockProtocol, lock_wait_ms: float, create_fn: Callable[[], _T | None],
    publish_fn: Callable[[_T], bool], on_discard: Callable[[_T], None],
    clock: Callable[[], float],
) -> AdmissionOutcome[_T]:
    """Создаёт слот вне lock, затем публикует под коротким pool_lock."""
    prep_t0 = clock()
    slot = create_fn()
    slot_prep_ms = max(0.0, (clock() - prep_t0) * 1000.0)
    if slot is None:
        return AdmissionOutcome(None, lock_wait_ms, slot_prep_ms, "create_failed")
    t_pub = clock()
    with pool_lock:
        lock_wait_ms += max(0.0, (clock() - t_pub) * 1000.0)
        published = publish_fn(slot)
    if not published:
        # Сброс отклонённого при гонке/drain слота выполняется вне pool_lock.
        on_discard(slot)
        return AdmissionOutcome(None, lock_wait_ms, slot_prep_ms, "publish_race")
    return AdmissionOutcome(slot, lock_wait_ms, slot_prep_ms, "admitted")


def admit_slot_unlocked(
    pending_table: PendingAdmissionTable, pool_lock: _LockProtocol, slot_key: str,
    is_admissible: Callable[[], bool], live_counts: Callable[[], tuple[int, int, int]],
    policy: PoolPolicy, total_mem_fn: Callable[[], int], free_mem_fn: Callable[[], int],
    create_fn: Callable[[], _T | None], publish_fn: Callable[[_T], bool],
    on_discard: Callable[[_T], None], clock: Callable[[], float] = time.monotonic,
) -> AdmissionOutcome[_T]:
    """Двухфазный допуск слота: тяжёлый cold I/O выполняется строго вне pool_lock."""
    t0 = clock()
    with pool_lock:
        lock_wait_ms = max(0.0, (clock() - t0) * 1000.0)
        if not is_admissible():
            return AdmissionOutcome(None, lock_wait_ms, 0.0, "not_admissible")
    if pending_table.has_key(slot_key):
        return AdmissionOutcome(None, lock_wait_ms, 0.0, "busy_pending")

    # Замеры памяти хоста выполняются вне pool_lock.
    total_mb = total_mem_fn()
    free_pct = free_mem_fn()
    res, reserve_wait_ms, denial_reason = _try_reserve_with_budget(
        pending_table, pool_lock, slot_key, is_admissible,
        live_counts, policy, total_mb, free_pct, clock,
    )
    lock_wait_ms += reserve_wait_ms
    if res is None:
        return AdmissionOutcome(None, lock_wait_ms, 0.0, denial_reason)
    try:
        return _create_and_publish(
            pool_lock, lock_wait_ms, create_fn, publish_fn, on_discard, clock,
        )
    finally:
        _ = pending_table.verify_and_release(res)
