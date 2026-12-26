"""Кэш отзыва слотов моста и общий набор компонентов отказоустойчивости пула."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Self

from core.failover_chain import FailoverTierPolicy
from core.failover_config import (
    _CONFIG_ENV,  # pyright: ignore[reportPrivateUsage]
    FailoverConfig, FailoverConfigError, RevocationCacheConfig, load_failover_config,
)
from core.overflow_budget import OverflowBudgetManager
from core.passthrough_client_gone import probe_sink_client_gone
from core.pool_wait_queue import PoolWaitQueue, QueueWaitDecision

type PoolPurpose = Literal["USER", "PROBE", "CANARY"]

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RevocationEntry:
    """Причина отзыва; ``expires_at=None`` — блокировка без срока."""

    reason: str
    expires_at: float | None

    def expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at


class BridgeRevocationCache:
    """Потокобезопасный ограниченный кэш отозванных слотов на монотонных часах.

    Одиночный 403 вызывающий записывает как cooldown (OPEN-04), а бессрочный
    hard block — только подтверждённый 401 или эскалированный 403.
    """

    def __init__(self, config: RevocationCacheConfig) -> None:
        if min(config.cooldown_ttl_s, config.tombstone_max_entries) <= 0:
            raise FailoverConfigError("revocation_cache limits must be positive")
        self._config: Final = config
        self._lock: Final = threading.Lock()
        self._entries: Final[dict[str, RevocationEntry]] = {}

    def record_cooldown(self, slot_id: str, reason: str, now: float | None = None) -> None:
        """Отозвать слот на ``cooldown_ttl_s``; hard block не ослабляется."""
        current = time.monotonic() if now is None else now
        with self._lock:
            previous = self._entries.get(slot_id)
            if previous is None or previous.expires_at is not None:
                if len(self._entries) >= self._config.tombstone_max_entries:
                    self._purge_expired_locked(current)
                expires_at = current + self._config.cooldown_ttl_s
                self._store_locked(slot_id, RevocationEntry(reason, expires_at))

    def record_hard_block(self, slot_id: str, reason: str, now: float | None = None) -> None:
        """Отозвать слот без срока, заменив cooldown; ``now`` — для единой сигнатуры."""
        with self._lock:
            self._store_locked(slot_id, RevocationEntry(reason, None))

    def lookup(self, slot_id: str, now: float | None = None) -> RevocationEntry | None:
        """Действующая запись слота либо ``None``."""
        current = time.monotonic() if now is None else now
        with self._lock:
            entry = self._entries.get(slot_id)
        return None if entry is None or entry.expired(current) else entry

    def is_revoked(self, slot_id: str, now: float | None = None) -> bool:
        return self.lookup(slot_id, now) is not None

    def purge_expired(self, now: float | None = None) -> int:
        """Удалить истёкшие cooldown и вернуть их число."""
        current = time.monotonic() if now is None else now
        with self._lock:
            return self._purge_expired_locked(current)

    def _purge_expired_locked(self, now: float) -> int:
        expired = [s for s, entry in self._entries.items() if entry.expired(now)]
        for slot in expired:
            del self._entries[slot]
        return len(expired)

    def _store_locked(self, slot_id: str, entry: RevocationEntry) -> None:
        _ = self._entries.pop(slot_id, None)
        if len(self._entries) >= self._config.tombstone_max_entries:
            # Cooldown вытесняется первым. Бессрочную запись вытесняет только hard block.
            cooldowns = (s for s, e in self._entries.items() if e.expires_at is not None)
            oldest = next(cooldowns, None)
            if oldest is None:
                if entry.expires_at is not None:
                    return
                oldest = next(iter(self._entries))
            del self._entries[oldest]
        self._entries[slot_id] = entry


def resolve_pool_purpose(headers: Mapping[str, str]) -> PoolPurpose:
    """Назначение аренды из внутреннего заголовка; неизвестное значение — USER."""
    raw = next((v for k, v in headers.items() if k.strip().lower() == "x-pool-purpose"), "")
    purpose = raw.strip().upper()
    return purpose if purpose in ("USER", "PROBE", "CANARY") else "USER"


@dataclass(frozen=True, slots=True)
class PoolResilienceRuntime:
    """Снимок политики вместе с её долгоживущими компонентами."""

    config: FailoverConfig
    queue: PoolWaitQueue
    overflow: OverflowBudgetManager
    revocations: BridgeRevocationCache

    @classmethod
    def from_config(cls, config: FailoverConfig, previous: Self | None = None) -> Self:
        """Собрать компоненты; при неизменной секции сохранить прежнее состояние."""
        fresh = cls(
            config, PoolWaitQueue(config), OverflowBudgetManager(config.overflow),
            BridgeRevocationCache(config.revocation_cache),
        )
        if previous is None:
            return fresh
        old = previous.config
        same_queue = (
            old.queue_classes, old.hysteresis, old.budgets.disconnect_poll_s
        ) == (
            config.queue_classes, config.hysteresis, config.budgets.disconnect_poll_s
        )
        same_cache = old.revocation_cache == config.revocation_cache
        return cls(
            config, previous.queue if same_queue else fresh.queue,
            previous.overflow if old.overflow == config.overflow else fresh.overflow,
            previous.revocations if same_cache else fresh.revocations,
        )

    def wait_for_slot(
        self, exchange: Any, marker: int | None, policy: FailoverTierPolicy
    ) -> QueueWaitDecision:
        """Ждать слот не дольше остатка попытки за вычетом резерва следующего уровня."""
        deadline_s = getattr(exchange.sink, "presend_deadline", None)
        cap_s, reserve_s = None, self.config.budgets.split_reserve_terminal_s
        if policy.allow_cross_provider_t2:
            reserve_s = self.config.budgets.split_reserve_next_hop_s
        if isinstance(deadline_s, int | float):
            cap_s = deadline_s - time.monotonic() - reserve_s
        return self.queue.wait_for_slot(
            _model(exchange), lambda: probe_sink_client_gone(exchange.sink),
            max_wait_s=cap_s, release_marker=marker,
        )

    def on_lease_released(self, exchange: Any, acquired_s: float, purpose: PoolPurpose) -> None:
        """Разбудить очередь; S_eff считается только по пользовательским запросам."""
        if self.config.flags.m2_queue_enabled:
            if purpose == "USER":
                self.queue.record_completion(_model(exchange), time.monotonic() - acquired_s)
            _ = self.queue.wake_on_release(_model(exchange))


def _model(exchange: Any) -> str:
    return str(exchange.request.get("model") or "")


class _RuntimeLoader:
    """Перечитывает конфиг при смене файла; негодный конфиг выключает функции."""

    def __init__(self) -> None:
        self._lock: Final = threading.Lock()
        self._signature: tuple[object, ...] | None = None
        self._active: PoolResilienceRuntime | None = None
        self._last_good: PoolResilienceRuntime | None = None

    def current(self) -> PoolResilienceRuntime | None:
        with self._lock:
            # Подпись снимается до чтения: правка во время загрузки даст ещё одну.
            signature = _config_signature()
            if signature != self._signature:
                self._signature, self._active = signature, None
                try:
                    config = load_failover_config()
                    self._active = PoolResilienceRuntime.from_config(config, self._last_good)
                    self._last_good = self._active
                except FailoverConfigError as exc:
                    _LOG.warning("[pool-lease] failover config rejected, features off: %s", exc)
            return self._active


def _config_signature() -> tuple[object, ...]:
    # Тот же путь по умолчанию, что у load_failover_config: здесь он нужен только для stat.
    configured = os.environ.get(_CONFIG_ENV, "config/pool_failover.yaml")
    try:
        stat = (Path(__file__).absolute().parent.parent / configured).stat()
    except (OSError, ValueError):
        return (configured,)
    return configured, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


_LOADER: Final = _RuntimeLoader()


def failover_runtime_from_config() -> PoolResilienceRuntime | None:
    """Общий на процесс runtime; ``None`` — конфиг негоден, действует прежний путь."""
    return _LOADER.current()
