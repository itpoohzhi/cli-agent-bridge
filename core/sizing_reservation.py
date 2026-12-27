# pyright: strict
"""Межпоколенческий реестр байтового резервирования памяти для sizing-слоя."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from types import TracebackType
from typing import Self

__all__ = [
    "HostMemoryBudget", "ReservationLease", "ReservationStats",
    "SizingReservationLedger", "get_default_ledger",
]


@dataclass(frozen=True, slots=True)
class HostMemoryBudget:
    """Бюджет памяти хоста для допуска параллельных слотов."""

    mem_limit_bytes: int
    mem_shared_bytes: int
    rss_budget_milli: int = 800
    max_slots: int | None = None

    def __post_init__(self) -> None:
        if type(self.mem_limit_bytes) is not int or self.mem_limit_bytes <= 0:
            raise ValueError("mem_limit_bytes must be a positive integer")
        if type(self.mem_shared_bytes) is not int or self.mem_shared_bytes < 0:
            raise ValueError("mem_shared_bytes must be a non-negative integer")
        if type(self.rss_budget_milli) is not int or not 0 < self.rss_budget_milli <= 1000:
            raise ValueError("rss_budget_milli must be an integer in (0, 1000]")
        if self.max_slots is not None and (type(self.max_slots) is not int or self.max_slots < 0):
            raise ValueError("max_slots must be a non-negative integer")

    @property
    def usable_bytes(self) -> int:
        """Доступный под слоты объём RSS после вычета общей памяти."""
        capped_bytes = (self.mem_limit_bytes * self.rss_budget_milli) // 1000
        return max(0, capped_bytes - self.mem_shared_bytes)


@dataclass(frozen=True, slots=True)
class ReservationStats:
    """Снимок текущего состояния резервирований реестра."""

    reserved_bytes: int
    active_slots: int
    usable_bytes: int
    available_bytes: int


class ReservationLease:
    """Аренда байтов памяти, привязанная к поколению конфигурации."""

    __slots__ = ("_generation", "_slot_rss_bytes", "_owner", "_released")

    def __init__(self, generation: int, slot_rss_bytes: int, ledger: SizingReservationLedger) -> None:
        self._generation = generation
        self._slot_rss_bytes = slot_rss_bytes
        self._owner = ledger
        self._released = False

    @property
    def generation(self) -> int:
        """Поколение конфигурации, в котором выдана аренда."""
        return self._generation

    @property
    def slot_rss_bytes(self) -> int:
        """Зарезервированный объём RSS слота в байтах."""
        return self._slot_rss_bytes

    @property
    def released(self) -> bool:
        """Признак того, что аренда уже освобождена."""
        return self._owner.is_lease_released(self)

    def release(self) -> None:
        """Идемпотентно и потокобезопасно возвращает байты в реестр."""
        self._owner.release_lease(self)

    def check_owner(self, ledger: SizingReservationLedger) -> None:
        if self._owner is not ledger:
            raise ValueError("lease belongs to another ledger")

    def mark_released_locked(self) -> bool:
        """Переводит флаг освобождения; вызывать только под замком реестра."""
        if self._released:
            return False
        self._released = True
        return True

    def is_released_locked(self) -> bool:
        """Возвращает флаг освобождения; вызывать только под замком реестра."""
        return self._released

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None) -> None:
        self.release()


class SizingReservationLedger:
    """Атомарный учёт зарезервированных байтов по всем активным поколениям."""

    def __init__(self, budget: HostMemoryBudget) -> None:
        self._lock = threading.Lock()
        self._budget = budget
        self._reserved_bytes = 0
        self._active_slots = 0

    @property
    def budget(self) -> HostMemoryBudget:
        """Потокобезопасный снимок текущего бюджета хоста."""
        with self._lock:
            return self._budget

    @property
    def reserved_bytes(self) -> int:
        """Суммарно зарезервированные байты по всем активным поколениям."""
        with self._lock:
            return self._reserved_bytes

    @property
    def active_slots(self) -> int:
        """Количество активных аренд по всем поколениям."""
        with self._lock:
            return self._active_slots

    def update_budget(self, budget: HostMemoryBudget) -> None:
        """Обновляет бюджет без сброса и изменения уже выданных аренд."""
        with self._lock:
            self._budget = budget

    def try_reserve(self, generation: int, slot_rss_bytes: int) -> ReservationLease | None:
        """Пытается атомарно зарезервировать байты под новый слот."""
        if type(generation) is not int:
            raise ValueError("generation must be an integer")
        if type(slot_rss_bytes) is not int or slot_rss_bytes <= 0:
            raise ValueError("slot_rss_bytes must be a positive integer")
        with self._lock:
            max_slots = self._budget.max_slots
            if max_slots is not None and self._active_slots >= max_slots:
                return None
            if self._reserved_bytes + slot_rss_bytes > self._budget.usable_bytes:
                return None
            self._reserved_bytes += slot_rss_bytes
            self._active_slots += 1
            return ReservationLease(generation=generation, slot_rss_bytes=slot_rss_bytes, ledger=self)

    def admissible_concurrency(self, slot_rss_bytes: int) -> int:
        """Возвращает допустимое число параллельных слотов для заданного RSS."""
        if type(slot_rss_bytes) is not int or slot_rss_bytes <= 0:
            raise ValueError("slot_rss_bytes must be a positive integer")
        with self._lock:
            budget = self._budget
        by_bytes = max(0, budget.usable_bytes // slot_rss_bytes)
        if budget.max_slots is not None:
            return min(by_bytes, budget.max_slots)
        return by_bytes

    def snapshot_stats(self) -> ReservationStats:
        """Возвращает согласованный снимок счётчиков и остатка бюджета."""
        with self._lock:
            usable = self._budget.usable_bytes
            reserved = self._reserved_bytes
            return ReservationStats(reserved, self._active_slots, usable, max(0, usable - reserved))

    def is_lease_released(self, lease: ReservationLease) -> bool:
        """Потокобезопасно читает состояние аренды под замком реестра."""
        lease.check_owner(self)
        with self._lock:
            return lease.is_released_locked()

    def release_lease(self, lease: ReservationLease) -> None:
        """Идемпотентно освобождает байты и слот аренды под замком реестра."""
        lease.check_owner(self)
        with self._lock:
            if not lease.mark_released_locked():
                return
            self._reserved_bytes -= lease.slot_rss_bytes
            self._active_slots -= 1


_DEFAULT_LEDGER = SizingReservationLedger(HostMemoryBudget(16 * 1024**3, 256 * 1024**2, 800))


def get_default_ledger() -> SizingReservationLedger:
    return _DEFAULT_LEDGER
