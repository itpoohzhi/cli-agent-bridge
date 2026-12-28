"""Coordinate late reader finalization and deferred HOME cleanup."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from threading import Event, Lock, Thread
from typing import Protocol

_LOG = logging.getLogger(__name__)
__all__ = ["DEFAULT_QUARANTINE_REGISTRY", "DeferredHomeGuard", "DeliveryGate", "JoinDisposition",
           "QuarantineRegistry", "ReapableReader", "classify_unjoined_reader", "handoff_late_readers"]
class JoinDisposition(StrEnum):
    OPEN = "open"
    JOINED = "joined"
    DEFERRED_READER = "deferred_reader"
    WRITER_STALLED = "writer_stalled"
    CANCELLED = "cancelled"
    QUARANTINED_LATE = "quarantined_late"  # Reserved for watcher quarantine telemetry.
class DeliveryGate:
    def __init__(self) -> None:
        self._lock = Lock()
        self._sealed: bool = False
        self._sink_depth: int = 0
    def try_enter_sink(self) -> bool:
        with self._lock:
            if self._sealed:
                return False
            self._sink_depth += 1
            return True
    def leave_sink(self) -> None:
        with self._lock:
            self._sink_depth = max(0, self._sink_depth - 1)
    def seal(self) -> None:
        with self._lock:
            self._sealed = True
    @property
    def sink_in_flight(self) -> bool:
        with self._lock:
            return self._sink_depth > 0
    @property
    def is_sealed(self) -> bool:
        with self._lock:
            return self._sealed
def classify_unjoined_reader(*, sink_in_flight: bool, cancelled: bool) -> JoinDisposition:
    if cancelled:
        return JoinDisposition.CANCELLED
    if sink_in_flight:
        return JoinDisposition.WRITER_STALLED
    return JoinDisposition.DEFERRED_READER
class ReapableReader(Protocol):
    @property
    def bound_cid(self) -> str | None: ...
    @property
    def is_finalized(self) -> bool: ...
    def is_reader_alive(self) -> bool: ...
    def interrupt_active_conn(self) -> None: ...
    def join_blocking(self) -> None: ...
    def finalize_exited(self) -> bool: ...
class DeferredHomeGuard:
    def __init__(self, readers: Sequence[ReapableReader], cleanup: Callable[[], None]) -> None:
        self._lock = Lock()
        self._readers: tuple[ReapableReader, ...] = tuple(readers)
        self._cleanup: Callable[[], None] | None = cleanup
        self._closed = Event()
    def try_close(self) -> bool:
        if not all(r.is_finalized for r in self._readers):
            return False
        with self._lock:
            if self._cleanup is None:
                already, fn = True, None
            else:
                fn, self._cleanup, already = self._cleanup, None, False
        if already:
            _ = self._closed.wait()
            return False
        assert fn is not None
        try:
            fn()
        finally:
            self._closed.set()
        return True
@dataclass(slots=True)
class _LateEntry:
    reader: ReapableReader
    cid: str | None
    guard: DeferredHomeGuard
    done: Event
    watching: bool = False
class QuarantineRegistry:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: list[_LateEntry] = []
        self._orphans: list[_LateEntry] = []
        self._active_watchers: int = 0
        self._sweep_wake = Event()
        self._sweeper: Thread | None = None
        self._sweep_poll_s: float = 0.0
    def _find_locked(self, reader: ReapableReader) -> _LateEntry | None:
        return next((e for e in self._entries if e.reader is reader), None)
    def _park_orphan_locked(self, entry: _LateEntry) -> None:
        if not any(item is entry for item in self._orphans):
            self._orphans.append(entry)
            if self._sweep_poll_s > 0.0:
                self._ensure_sweeper_locked()
    def notify_exit(self, *, poll_s: float) -> None:
        with self._lock:
            if poll_s > 0.0:
                self._sweep_poll_s = poll_s
            if self._orphans or self._entries:
                self._ensure_sweeper_locked()
    def _ensure_sweeper_locked(self) -> None:
        self._sweep_wake.set()
        if self._sweeper is None or not self._sweeper.is_alive():
            try:
                self._sweeper = Thread(target=self._run_sweeper, name="agy-orphan-sweeper", daemon=True)
                self._sweeper.start()
            except (RuntimeError, OSError):
                self._sweeper = None
    def _run_sweeper(self) -> None:
        while True:
            self._sweep_wake.clear()
            _ = self.sweep_orphans()
            with self._lock:
                if not self._orphans and not self._sweep_wake.is_set():
                    self._sweeper = None
                    return
                wait_s = self._sweep_poll_s
            _ = self._sweep_wake.wait(wait_s if wait_s > 0.0 else 0.1)
    def _unique_locked(self, pred: Callable[[_LateEntry], bool]) -> list[_LateEntry]:
        out: list[_LateEntry] = []
        seen: set[int] = set()
        for e in (*self._entries, *self._orphans):
            if id(e) not in seen and pred(e):
                seen.add(id(e))
                out.append(e)
        return out
    def _drop_ids_locked(self, ids: set[int]) -> None:
        if ids:
            self._entries = [e for e in self._entries if id(e) not in ids]
            self._orphans = [e for e in self._orphans if id(e) not in ids]
    def _complete_reader(self, reader: ReapableReader) -> None:
        with self._lock:
            matched = self._unique_locked(lambda e: e.reader is reader)
            self._drop_ids_locked({id(e) for e in matched})
        for e in matched:
            e.done.set()
            _ = e.guard.try_close()
    def register_late(self, readers: Sequence[ReapableReader], guard: DeferredHomeGuard) -> None:
        with self._lock:
            for r in readers:
                if not r.is_finalized:
                    existing = self._find_locked(r)
                    if existing is not None:
                        existing.guard = guard
                    else:
                        self._entries.append(_LateEntry(r, r.bound_cid, guard, Event()))
    def _claim_slot(self, reader: ReapableReader, max_watchers: int) -> tuple[_LateEntry | None, bool]:
        with self._lock:
            entry = self._find_locked(reader)
            if entry is None:
                g = DeferredHomeGuard((reader,), lambda: None)
                entry = _LateEntry(reader, reader.bound_cid, g, Event())
                self._entries.append(entry)
            if entry.watching:
                return entry, False
            if self._active_watchers >= max_watchers:
                self._park_orphan_locked(entry)
                active, orphans = self._active_watchers, len(self._orphans)
            else:
                entry.watching = True
                self._active_watchers += 1
                return entry, True
        _LOG.warning("agy_sqlite_quarantine_saturated active_watchers=%d orphans=%d", active, orphans)
        return None, False
    def _spawn_and_wait(self, entry: _LateEntry, wait_s: float) -> bool:
        t = Thread(target=self._watch_entry, args=(entry,), name="agy-late-watcher", daemon=True)
        try:
            t.start()
        except (RuntimeError, OSError) as exc:
            with self._lock:
                entry.watching = False
                self._active_watchers = max(0, self._active_watchers - 1)
                self._park_orphan_locked(entry)
            _LOG.warning("agy_sqlite_orphan_cleanup_deferred err=%s", exc)
            return False
        if wait_s <= 0.0:
            return False
        t.join(timeout=wait_s)
        if not t.is_alive():
            return True
        with self._lock:
            active, orphans = self._active_watchers, len(self._orphans)
        _LOG.warning("agy_sqlite_late_reader_quarantined active_watchers=%d orphans=%d", active, orphans)
        return False
    def reap_bounded(self, reader: ReapableReader, *, wait_s: float, max_watchers: int) -> bool:
        reader.interrupt_active_conn()
        if not reader.is_reader_alive():
            reader.join_blocking()
            _ = reader.finalize_exited()
            self._complete_reader(reader)
            return True
        entry, claimed = self._claim_slot(reader, max_watchers)
        if entry is None:
            if max_watchers <= 0 and wait_s > 0.0:
                reader.join_blocking()
                finalized = reader.finalize_exited()
                self._complete_reader(reader)
                return finalized
            return False
        if not claimed:
            if wait_s > 0.0:
                _ = entry.done.wait(wait_s)
            return entry.done.is_set()
        return self._spawn_and_wait(entry, wait_s)
    def _watch_entry(self, entry: _LateEntry) -> None:
        try:
            entry.reader.join_blocking()
            _ = entry.reader.finalize_exited()
        finally:
            with self._lock:
                self._drop_ids_locked({id(entry)})
                entry.watching = False
                self._active_watchers = max(0, self._active_watchers - 1)
            entry.done.set()
            _ = entry.guard.try_close()
            _ = self.sweep_orphans()
    def reap_fallback(self, readers: Sequence[ReapableReader], guard: DeferredHomeGuard, *, max_watchers: int) -> None:
        for reader in readers:
            reap_fn = getattr(reader, "reap", None)
            if callable(reap_fn):
                _ = reap_fn()
            else:
                _ = self.reap_bounded(reader, wait_s=0.0, max_watchers=max_watchers)
        _ = guard.try_close()
        _ = self.sweep_orphans()
    def await_cid_release(self, cid: str, *, timeout_s: float) -> bool:
        _ = self.sweep_orphans(cid_filter=cid)
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._lock:
            pending = self._unique_locked(lambda e: e.cid == cid)
        if not pending:
            return True
        for entry in pending:
            entry.reader.interrupt_active_conn()
            _ = entry.done.wait(max(0.0, deadline - time.monotonic()))
        _ = self.sweep_orphans(cid_filter=cid)
        with self._lock:
            busy = any(e.cid == cid for e in (*self._entries, *self._orphans))
            active, orphans = self._active_watchers, len(self._orphans)
        if busy:
            _LOG.warning("agy_sqlite_cid_busy_late_reader active_watchers=%d orphans=%d", active, orphans)
            return False
        return True
    def sweep_orphans(self, *, cid_filter: str | None = None) -> int:
        with self._lock:
            reaped = self._unique_locked(lambda e: (cid_filter is None or e.cid == cid_filter)
                                         and not e.watching and not e.reader.is_reader_alive())
            for entry in reaped:
                entry.watching = True
        for entry in reaped:
            finalized = False
            try:
                finalized = entry.reader.finalize_exited()
            except Exception as exc:
                _LOG.warning("agy_sqlite_orphan_finalize_failed err=%s", type(exc).__name__)
            finally:
                with self._lock:
                    entry.watching = False
                    if finalized:
                        self._drop_ids_locked({id(entry)})
                if finalized:
                    entry.done.set()
                    try:
                        _ = entry.guard.try_close()
                    except Exception as exc:
                        _LOG.warning("agy_sqlite_orphan_close_failed err=%s", type(exc).__name__)
        return len(reaped)
    def stats(self) -> tuple[int, int, int]:
        with self._lock:
            return (len(self._entries), self._active_watchers, len(self._orphans))
DEFAULT_QUARANTINE_REGISTRY: QuarantineRegistry = QuarantineRegistry()
def handoff_late_readers(
    readers: Sequence[ReapableReader], cleanup: Callable[[], None], *,
    submit: Callable[[Sequence[ReapableReader], Callable[[], None]], bool],
    max_watchers: int,
) -> bool:
    guard = DeferredHomeGuard(readers, cleanup)
    DEFAULT_QUARANTINE_REGISTRY.register_late(readers, guard)
    def _close_guard() -> None:
        _ = guard.try_close()
    if submit(readers, _close_guard):
        return True
    DEFAULT_QUARANTINE_REGISTRY.reap_fallback(readers, guard, max_watchers=max_watchers)
    return False
