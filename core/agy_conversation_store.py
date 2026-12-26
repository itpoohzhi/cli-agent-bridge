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
    """LRU-хранилище с TTL и независимыми эпохами инвалидации."""
    def __init__(self, *, max_entries: int = 256, ttl_s: float = 1800.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._records: OrderedDict[tuple[str, str], tuple[ConversationRecord, float]] = OrderedDict()
        self._v2: OrderedDict[tuple[str, str], tuple[ConversationRecord, int, str, float]] = OrderedDict()
        self._epoch: int = 0
        self._v2_epoch: int = 0
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = float(ttl_s)
        self._clock = clock

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch
    def current_epoch(self) -> int:
        return self.epoch
    def peek(self, key: tuple[str, str]) -> ConversationRecord | None:
        with self._lock:
            record = self._live_record(key)
            if record is not None:
                self._records.move_to_end(key)
            return record
    def claim(self, key: tuple[str, str], record: ConversationRecord) -> int | None:
        with self._lock:
            existing = self._live_record(key)
            if existing is None or existing != record:
                return None
            _ = self._records.pop(key)
            return self._epoch
    def commit(self, key: tuple[str, str], record: ConversationRecord, *,
               expected_epoch: int, is_enabled: Callable[[], bool] | None = None) -> bool:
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
        with self._lock:
            removed = len(self._records)
            self._records.clear()
            self._epoch += 1
            return removed
    def size(self) -> int:
        with self._lock:
            return len(self._records)
    def _expired(self, ts: float, now: float) -> bool:
        return now - ts >= self._ttl_s
    def _live_record(self, key: tuple[str, str]) -> ConversationRecord | None:
        entry = self._records.get(key)
        if entry is not None and self._expired(entry[1], self._clock()):
            del self._records[key]
            return None
        return entry[0] if entry is not None else None

    @property
    def v2_epoch(self) -> int:
        with self._lock:
            return self._v2_epoch
    def _v2_live(self, key: tuple[str, str]) -> tuple[ConversationRecord, int, str] | None:
        entry = self._v2.get(key)
        if entry is not None and not entry[2] and self._expired(entry[3], self._clock()):
            del self._v2[key]
            return None
        return (entry[0], entry[1], entry[2]) if entry is not None else None
    def peek_v2_snapshot(self, key: tuple[str, str]) -> tuple[ConversationRecord | None, int, int]:
        """Возвращает (record, version, v2_epoch) за один захват блокировки."""
        with self._lock:
            live = self._v2_live(key)
            if live is None:
                return None, 0, self._v2_epoch
            self._v2.move_to_end(key)
            return live[0], live[1], self._v2_epoch
    def peek_v2(self, key: tuple[str, str]) -> tuple[ConversationRecord, int] | None:
        record, version, _ = self.peek_v2_snapshot(key)
        return None if record is None else (record, version)
    def lease_v2(self, key: tuple[str, str], expected_version: int, lease_token: str, *,
                 expected_v2_epoch: int | None = None) -> int | None:
        with self._lock:
            if expected_v2_epoch is not None and self._v2_epoch != expected_v2_epoch:
                return None
            live = self._v2_live(key)
            if live is None or not lease_token or live[1] != expected_version or (live[2] and live[2] != lease_token):
                return None
            self._v2[key] = (live[0], live[1], lease_token, self._v2[key][3])
            self._v2.move_to_end(key)
            return live[1]
    def _evict_v2_one(self) -> bool:
        evict_key = next((key for key, val in self._v2.items() if not val[2]), None)
        if evict_key is None:
            return False
        del self._v2[evict_key]
        return True
    def ack_v2(self, key: tuple[str, str], record: ConversationRecord, *,
               expected_version: int, lease_token: str, expected_v2_epoch: int | None = None) -> tuple[bool, str]:
        with self._lock:
            if expected_v2_epoch is not None and self._v2_epoch != expected_v2_epoch:
                return False, "resume_conflict"
            live = self._v2_live(key)
            if live is None:
                if expected_version != 0:
                    return False, "resume_conflict"
                if len(self._v2) >= self._max_entries and not self._evict_v2_one():
                    return False, "resume_conflict"
            elif not lease_token or (live[1], live[2]) != (expected_version, lease_token):
                return False, "resume_conflict"
            self._v2[key] = (record, expected_version + 1, "", self._clock())
            self._v2.move_to_end(key)
            return True, ""
    def release_v2(self, key: tuple[str, str], lease_token: str) -> bool:
        with self._lock:
            live = self._v2_live(key)
            if live is None or not lease_token or live[2] != lease_token:
                return False
            self._v2[key] = (live[0], live[1], "", self._v2[key][3])
            return True
    def clear_v2(self) -> int:
        with self._lock:
            removed = len(self._v2)
            self._v2.clear()
            self._v2_epoch += 1
            return removed
    def size_v2(self) -> int:
        with self._lock:
            return len(self._v2)
