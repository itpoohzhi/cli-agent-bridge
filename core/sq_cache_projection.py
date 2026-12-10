"""Ограниченная потокобезопасная проекция карантина в совместимый кэш."""

import math
from dataclasses import dataclass
from threading import RLock

from core.sq_types import PairKey


@dataclass(frozen=True, slots=True)
class CacheProjectionDelta:
    """Неизменяемое намерение изменения кэша с поколением пары."""

    cache_key: str
    action: str
    expires_at_s: float
    boot_id: str
    epoch: int
    pair_version: int
    reason: str = "sliding_quarantine"

    def __post_init__(self) -> None:
        """Отклоняет неподдерживаемые действия и некорректные поколения."""
        if self.action not in ("set", "clear"):
            raise ValueError("action: требуется set или clear")
        for value in (self.cache_key, self.boot_id):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Требуется непустой идентификатор")
        for value in (self.epoch, self.pair_version):
            if type(value) is not int or value < 0:
                raise ValueError("Требуется неотрицательное целое поколение")
        if isinstance(self.expires_at_s, bool) or not math.isfinite(self.expires_at_s):
            raise ValueError("Требуется конечное время")
        if self.expires_at_s < 0:
            raise ValueError("Время не может быть отрицательным")


class CoalescingCacheProjector:
    """Объединяет намерения; хранит версии после выдачи без вытеснения защиты."""

    def __init__(self, max_keys: int = 128) -> None:
        """Настраивает ёмкость; переполнение отклоняет новые ключи до смены эпохи."""
        if type(max_keys) is not int or not 1 <= max_keys <= 128:
            raise ValueError("max_keys: требуется целое от 1 до 128")
        self._max_keys = max_keys
        self._pending: dict[str, CacheProjectionDelta] = {}
        self._stamps: dict[str, CacheProjectionDelta] = {}
        self._current_epoch = 0
        self._boot_id: str | None = None
        self._lock = RLock()

    def _advance(self, epoch: int) -> None:
        """Сдвигает глобальный барьер, удаляя только предыдущие эпохи."""
        if epoch > self._current_epoch:
            self._current_epoch = epoch
            self._boot_id = None
            self._pending = {
                key: delta for key, delta in self._pending.items() if delta.epoch >= epoch
            }
            self._stamps = {
                key: delta for key, delta in self._stamps.items() if delta.epoch >= epoch
            }

    def _enqueue(self, delta: CacheProjectionDelta) -> bool:
        """Атомарно проверяет эпоху, загрузку, версию пары и свободную ёмкость."""
        with self._lock:
            if delta.epoch < self._current_epoch:
                return False
            self._advance(delta.epoch)
            if self._boot_id is not None and delta.boot_id != self._boot_id:
                return False
            previous = self._stamps.get(delta.cache_key)
            if previous is not None and delta.pair_version < previous.pair_version:
                return False
            if previous is None and len(self._stamps) >= self._max_keys:
                return False
            self._boot_id = delta.boot_id
            self._stamps[delta.cache_key] = delta
            self._pending[delta.cache_key] = delta
            return True

    def enqueue_set(
        self, pair: PairKey, expires_at_s: float, boot_id: str,
        epoch: int, pair_version: int,
    ) -> bool:
        """Объединяет установку карантина, возвращая признак допуска поколения."""
        return self._enqueue(CacheProjectionDelta(
            cache_key=f"{pair.model_id}@{pair.transport_id}", action="set",
            expires_at_s=expires_at_s, boot_id=boot_id, epoch=epoch,
            pair_version=pair_version,
        ))

    def enqueue_clear(
        self, pair: PairKey, boot_id: str, epoch: int, pair_version: int,
    ) -> bool:
        """Объединяет снятие карантина с той же защитой, что у установки."""
        return self._enqueue(CacheProjectionDelta(
            cache_key=f"{pair.model_id}@{pair.transport_id}", action="clear",
            expires_at_s=0.0, boot_id=boot_id, epoch=epoch, pair_version=pair_version,
        ))

    def freeze(self, new_epoch: int) -> None:
        """Ставит монотонный барьер OFF/перезапуска для всех старых намерений."""
        if type(new_epoch) is not int or new_epoch < 0:
            raise ValueError("new_epoch: требуется неотрицательное целое")
        with self._lock:
            self._advance(new_epoch)

    def drain(self, max_items: int = 128) -> tuple[CacheProjectionDelta, ...]:
        """Атомарно выдаёт намерения по ключу, сохраняя защиту уже выданных версий."""
        if type(max_items) is not int or max_items < 0:
            raise ValueError("max_items: требуется неотрицательное целое")
        with self._lock:
            keys = sorted(self._pending)[:max_items]
            return tuple(self._pending.pop(key) for key in keys)
