"""Координатор fan-out: независимые FSM-синки, tail recovery, overflow и epoch-quiesce."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import cast, final

from core.telemetry_ack_store import append_overflow_gap, load_ack_cursor, save_ack_cursor
from core.telemetry_contracts import (
    EventRecordLike, MetricsSnapshot, SegmentKey, SessionIndexSummary, SinkAckCursor,
    SinkAdapterProtocol as _SinkAdapter, SinkName, SinkOverflowGap, SinkState, SnapshotProvider,
)
from core.telemetry_sink_fsm import SinkFsmDecision, SinkFsmEvent, SinkFsmSnapshot, transition
from core.telemetry_spool_ingest import SegmentBatch

_TAIL_LIMIT, _ORDER = 100, (SinkName.DB, SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL)
_SECONDARY = frozenset((SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL))
_LIVE = frozenset((SinkState.ACTIVE, SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW))
type _DbSink = Callable[[Sequence[EventRecordLike]], int] | _SinkAdapter | None


def _event_key(event: EventRecordLike) -> str:
    return next((value for name in ("event_id", "_spool_id", "request_id")
                 if isinstance(value := event.get(name), str) and value), "")


@final
class _CallbackSink:
    sink_name = SinkName.DB

    def __init__(self, writer: Callable[[Sequence[EventRecordLike]], int]) -> None: self._writer = writer

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        return self._writer(events)

    def recover_tail_keys(self, limit: int) -> frozenset[str]: return frozenset()


@dataclass(slots=True)
class _Runtime:
    adapter: _SinkAdapter | None
    fsm: SinkFsmSnapshot
    cursor: SinkAckCursor | None = None
    tail_keys: frozenset[str] = frozenset()
    overflow: int = 0


def _adapt(value: object, sink: SinkName) -> _SinkAdapter | None:
    if value is None:
        return None
    if all(callable(getattr(value, name, None)) for name in ("write_batch", "recover_tail_keys")):
        return cast(_SinkAdapter, value)
    if sink is SinkName.DB and callable(value):
        return _CallbackSink(cast(Callable[[Sequence[EventRecordLike]], int], value))
    raise TypeError(f"{sink.value} sink must implement write_batch/recover_tail_keys")


def _initial_state(sink: SinkName, cursor: SinkAckCursor | None, enabled: bool) -> SinkState:
    if cursor and cursor.state in (SinkState.DISABLED, SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW):
        return cursor.state
    return SinkState.ACTIVE if enabled else SinkState.DISABLED


def _initial_fsm(sink: SinkName, cursor: SinkAckCursor | None, enabled: bool, epoch: int) -> SinkFsmSnapshot:
    return SinkFsmSnapshot(sink, _initial_state(sink, cursor, enabled), epoch,
                           cursor.error_count if cursor else 0, cursor.next_retry_epoch if cursor else 0.0)


def _pending_events(batch: SegmentBatch, cursor: SinkAckCursor | None, tail: frozenset[str]) -> list[EventRecordLike]:
    if cursor and cursor.offset >= batch.end_offset:
        return []
    seen, events = set(tail), []
    for event in batch.events:
        key = _event_key(event)
        if key:
            if key in seen:
                continue
            seen.add(key)
        events.append(event)
    return events


class TelemetryFanoutCoordinator(SnapshotProvider):
    """Последовательный fan-out с lock-free читаемым снимком метрик."""

    def __init__(
        self, spool_dir: str, db_sink: _DbSink, usage_jsonl_sink: _SinkAdapter | None = None,
        cli_usage_jsonl_sink: _SinkAdapter | None = None,
    ) -> None:
        self._spool_dir = spool_dir
        supplied = (db_sink, usage_jsonl_sink, cli_usage_jsonl_sink)
        adapters = {s: _adapt(a, s) for s, a in zip(_ORDER, supplied, strict=True)}
        self._runtimes = {
            s: _Runtime(adapters[s], SinkFsmSnapshot(s, SinkState.ACTIVE if adapters[s] else SinkState.DISABLED, 0))
            for s in _ORDER
        }
        self._write_lock, self._state_lock, self._snapshot_lock = threading.Lock(), threading.Lock(), threading.Lock()
        self._snapshot, self._segment_key, self._epoch, self._quiesced = MetricsSnapshot(), None, 0, False
        self._publish()

    @property
    def epoch(self) -> int: return self._epoch

    def get_snapshot(self) -> MetricsSnapshot: return self._snapshot
    def set_session_index_summary(self, summary: SessionIndexSummary) -> None:

        with self._snapshot_lock:
            self._snapshot = replace(self._snapshot, session_index=summary, updated_epoch=time.time())

    def _publish(self) -> None:
        states = tuple((s.value, self._runtimes[s].fsm.state.value) for s in _ORDER)
        counts = tuple((s.value, self._runtimes[s].overflow) for s in _ORDER)
        with self._snapshot_lock:
            self._snapshot = replace(self._snapshot, sink_states=states, sink_overflow_counts=counts, updated_epoch=time.time())

    def _transition(self, sink: SinkName, kind: str, *, overflow: bool = False) -> SinkFsmDecision:
        decision = transition(self._runtimes[sink].fsm, SinkFsmEvent(kind, self._epoch, time.time(), overflow_detected=overflow))
        self._runtimes[sink].fsm = decision.next_snapshot
        return decision

    @staticmethod
    def _recover_keys(adapter: _SinkAdapter | None) -> frozenset[str]:
        if adapter is None:
            return frozenset()
        try:
            return frozenset(adapter.recover_tail_keys(_TAIL_LIMIT))
        except Exception:  # noqa: BLE001 - отказ одного синка не блокирует остальные
            return frozenset()

    def _begin_segment(self, key: SegmentKey) -> None:
        previous = self._segment_key
        if previous and (previous.segment_uid, previous.first_line_sha256) == (key.segment_uid, key.first_line_sha256):
            return
        self._segment_key, self._epoch = key, self._epoch + 1
        for sink, runtime in self._runtimes.items():
            cursor = load_ack_cursor(self._spool_dir, sink, key)
            runtime.cursor = cursor
            runtime.fsm = _initial_fsm(sink, cursor, runtime.adapter is not None, self._epoch)
            runtime.tail_keys = self._recover_keys(runtime.adapter)

    def _store_cursor(self, cursor: SinkAckCursor) -> None:
        try:
            save_ack_cursor(self._spool_dir, cursor)
        except OSError:
            pass
        self._runtimes[cursor.sink].cursor = cursor

    def _save_ack(self, sink: SinkName, batch: SegmentBatch, state: SinkState, events: Sequence[EventRecordLike]) -> None:
        runtime, previous = self._runtimes[sink], self._runtimes[sink].cursor
        cursor = SinkAckCursor(
            sink, batch.segment_key, max(previous.offset if previous else 0, batch.end_offset),
            _event_key(events[-1]) if events else (previous.last_event_key if previous else ""),
            state, runtime.fsm.consecutive_errors, runtime.fsm.next_retry_epoch,
        )
        self._store_cursor(cursor)

    def _gap(self, sink: SinkName, key: SegmentKey, dropped: int, reason: str) -> None:
        self._runtimes[sink].overflow += dropped
        try:
            append_overflow_gap(self._spool_dir, SinkOverflowGap(sink, key, dropped, time.time(), reason))
        except OSError:
            pass

    def _write_sink(self, sink: SinkName, batch: SegmentBatch, epoch: int) -> int:
        runtime = self._runtimes[sink]
        with self._state_lock:
            if self._quiesced or epoch != self._epoch or runtime.fsm.state in (SinkState.DISABLED, SinkState.QUIESCING, SinkState.QUIESCED):
                return 0
            events = _pending_events(batch, runtime.cursor, runtime.tail_keys)
            if not events:
                if runtime.cursor is None or runtime.cursor.offset < batch.end_offset:
                    self._save_ack(sink, batch, runtime.fsm.state, events)
                return 0
            if not self._transition(sink, "write").accepted:
                return 0
            adapter = runtime.adapter
        try:
            written = int(adapter.write_batch(events)) if adapter else -1
        except Exception:  # noqa: BLE001 - fail-open с изоляцией только отказавшего синка
            written = -1
        return self._finish_write(sink, batch, events, written)

    def _finish_write(self, sink: SinkName, batch: SegmentBatch, events: Sequence[EventRecordLike], written: int) -> int:
        delivered = written if 0 <= written <= len(events) else 0
        with self._state_lock:
            success = delivered == len(events)
            decision = self._transition(sink, "error", overflow=sink is not SinkName.DB) if not success else None
            if success or sink is not SinkName.DB:
                self._save_ack(sink, batch, SinkState.ACTIVE if success else SinkState.DEGRADED_OVERFLOW, events)
            if success:
                self._transition(sink, "success")
            elif decision is not None and decision.record_gap:
                self._gap(sink, batch.segment_key, len(events) - delivered, "secondary_sink_lag")
            return delivered

    def process_batch(self, batch: SegmentBatch, *, epoch: int | None = None) -> int:
        """Разослать пачку; DB идёт первой, её отказ не блокирует здоровые JSONL."""
        with self._write_lock:
            with self._state_lock:
                if self._quiesced or (epoch is not None and epoch != self._epoch):
                    return 0
                self._begin_segment(batch.segment_key)
                current = self._epoch
            written = 0
            for sink in _ORDER:
                result = self._write_sink(sink, batch, current)
                if sink is SinkName.DB:
                    written = result
            self._publish()
            return written

    fanout_batch = process_batch
    def report_overflow(self, sink: SinkName, key: SegmentKey, dropped_events: int, reason: str = "secondary_lag") -> None:
        """Изолировать отставший вторичный синок, сохранив DB и здоровые JSONL."""
        if sink not in _SECONDARY or dropped_events <= 0:
            return
        with self._write_lock, self._state_lock:
            if self._quiesced:
                return
            self._begin_segment(key)
            decision = self._transition(sink, "error", overflow=True)
            cursor = self._runtimes[sink].cursor
            if cursor and decision.accepted:
                self._store_cursor(replace(cursor, state=SinkState.DEGRADED_OVERFLOW))
            if decision.record_gap:
                self._gap(sink, key, dropped_events, reason)
        self._publish()

    def set_enabled(self, enabled: bool) -> None:
        """Симметричный kill-switch настроенных синков."""
        with self._write_lock:
            with self._state_lock:
                if self._quiesced:
                    return
                for sink, runtime in self._runtimes.items():
                    if runtime.adapter:
                        self._transition(sink, "enable" if enabled else "disable")
            self._publish()

    def quiesce(self, timeout_s: float = 1.0) -> bool:
        """Закрыть epoch-барьер и дождаться записи; после возврата новых записей нет."""
        with self._state_lock:
            if not self._quiesced:
                self._epoch += 1
                self._quiesced = True
                for sink, runtime in self._runtimes.items():
                    if runtime.fsm.state is SinkState.DISABLED:
                        self._transition(sink, "enable")
                    if runtime.fsm.state in _LIVE:
                        self._transition(sink, "quiesce")
                        self._transition(sink, "quiesced")
            self._publish()
        if not self._write_lock.acquire(timeout=max(0.0, float(timeout_s))):
            raise TimeoutError("quiesce timed out with an in-flight fan-out")
        try:
            self._publish()
        finally:
            self._write_lock.release()
        return True
