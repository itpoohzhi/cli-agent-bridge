"""Потокобезопасное in-memory хранилище идентификаторов разговоров AGY."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import final


@dataclass(frozen=True, slots=True)
class PromptCheckpoint:
    """Неизменяемый отпечаток уже отправленного prompt."""

    length: int
    digest: str
    echo: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    """Неизменяемая запись о разговоре, пригодном для resume."""

    cid: str
    checkpoint: PromptCheckpoint
    input_tokens: int


@final
class AgyConversationStore:
    """LRU-хранилище с TTL и эпохой инвалидации."""

    def __init__(
        self,
        *,
        max_entries: int = 256,
        ttl_s: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._records: OrderedDict[tuple[str, str], tuple[ConversationRecord, float]] = (
            OrderedDict()
        )
        self._epoch: int = 0
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = float(ttl_s)
        self._clock = clock

    @property
    def epoch(self) -> int:
        """Текущая эпоха; растёт при каждом clear()."""
        with self._lock:
            return self._epoch

    def current_epoch(self) -> int:
        """Метод-эквивалент свойства epoch."""
        return self.epoch

    def peek(self, key: tuple[str, str]) -> ConversationRecord | None:
        """Возвращает живую запись, не изымая её, и освежает LRU-позицию."""
        with self._lock:
            record = self._live_record(key)
            if record is not None:
                self._records.move_to_end(key)
            return record

    def claim(self, key: tuple[str, str], record: ConversationRecord) -> int | None:
        """Изымает совпадающую запись и возвращает эпоху захвата."""
        with self._lock:
            existing = self._live_record(key)
            if existing is None or existing != record:
                return None
            _ = self._records.pop(key)
            return self._epoch

    def commit(
        self,
        key: tuple[str, str],
        record: ConversationRecord,
        *,
        expected_epoch: int,
        is_enabled: Callable[[], bool] | None = None,
    ) -> bool:
        """Сохраняет запись, если resume включён и эпоха не изменилась."""
        if is_enabled is not None and not is_enabled():
            return False
        with self._lock:
            if self._epoch != expected_epoch:
                return False
            self._records[key] = (record, self._clock())
            self._records.move_to_end(key)
            while len(self._records) > self._max_entries:
                _ = self._records.popitem(last=False)
            return True

    def clear(self) -> int:
        """Удаляет все записи, сдвигает эпоху и возвращает число удалённых."""
        with self._lock:
            removed = len(self._records)
            self._records.clear()
            self._epoch += 1
            return removed

    def size(self) -> int:
        """Число записей, включая ещё не вычищенные просроченные."""
        with self._lock:
            return len(self._records)

    def _expired(self, ts: float, now: float) -> bool:
        return now - ts >= self._ttl_s

    def _live_record(self, key: tuple[str, str]) -> ConversationRecord | None:
        """Вызывается только под lock; просроченную запись удаляет."""
        entry = self._records.get(key)
        if entry is None:
            return None
        record, ts = entry
        if self._expired(ts, self._clock()):
            del self._records[key]
            return None
        return record
