"""Independent sink fan-out with durable gaps, monotonic retries and a quiesce barrier."""

from __future__ import annotations

import json
import os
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
from core.telemetry_gap_journal import read_records, same_segment
from core.telemetry_sink_fsm import SinkFsmDecision, SinkFsmEvent, SinkFsmSnapshot, event_key, initial_fsm, pending_events, transition
from core.telemetry_spool_ingest import SegmentBatch

_TAIL_LIMIT, _ORDER = 100, (SinkName.DB, SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL)
_SECONDARY = frozenset((SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL))
type _DbSink = Callable[[Sequence[EventRecordLike]], int] | _SinkAdapter | None


@final
class _CallbackSink:
    sink_name = SinkName.DB
    def __init__(self, writer: Callable[[Sequence[EventRecordLike]], int]) -> None: self._writer = writer
    def write_batch(self, events: Sequence[EventRecordLike]) -> int: return self._writer(events)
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


def _event_ends(spool_dir: str, batch: SegmentBatch) -> tuple[int, ...]:
    """Recover exact physical offsets; synthetic batches retain their index-based contract."""
    supplied = getattr(batch, "event_end_offsets", ())
    if supplied and len(supplied) == len(batch.events):
        return tuple(supplied)
    try:
        path = os.path.join(spool_dir, os.path.basename(batch.segment_key.rel_path))
        with open(path, "rb") as stream:
            stream.seek(batch.start_offset)
            ends, index = [], 0
            while stream.tell() < batch.end_offset and index < len(batch.events):
                raw = stream.readline(batch.end_offset - stream.tell())
                if not raw:
                    break
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if row == batch.events[index]:
                    ends.append(stream.tell())
                    index += 1
            if index == len(batch.events):
                return tuple(ends)
    except OSError:
        pass
    size = batch.end_offset - batch.start_offset
    return tuple(batch.start_offset + size * i // len(batch.events) for i in range(1, len(batch.events) + 1))


class TelemetryFanoutCoordinator(SnapshotProvider):
    """Serial writes with a separately published, nonblocking metrics snapshot."""
    def __init__(
        self, spool_dir: str, db_sink: _DbSink, usage_jsonl_sink: _SinkAdapter | None = None,
        cli_usage_jsonl_sink: _SinkAdapter | None = None,
    ) -> None:
        self._spool_dir = spool_dir
        adapters = {s: _adapt(a, s) for s, a in zip(_ORDER, (db_sink, usage_jsonl_sink, cli_usage_jsonl_sink), strict=True)}
        self._enabled = {s: adapters[s] is not None for s in _ORDER}
        self._runtimes = {s: _Runtime(adapters[s], initial_fsm(SinkFsmSnapshot(s, SinkState.DISABLED, 0), None, self._enabled[s], 0, time.monotonic())) for s in _ORDER}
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
        decision = transition(self._runtimes[sink].fsm, SinkFsmEvent(kind, self._epoch, time.monotonic(), overflow))
        self._runtimes[sink].fsm = decision.next_snapshot
        return decision

    @staticmethod
    def _recover_keys(adapter: _SinkAdapter | None) -> frozenset[str]:
        try:
            return frozenset(adapter.recover_tail_keys(_TAIL_LIMIT)) if adapter else frozenset()
        except Exception:
            return frozenset()  # noqa: BLE001 - isolate adapter failure

    def _begin_segment(self, key: SegmentKey) -> bool:
        with self._state_lock:
            if self._quiesced:
                return False
            if self._segment_key and same_segment(self._segment_key, key):
                return True
        recovered = {s: (load_ack_cursor(self._spool_dir, s, key), self._recover_keys(r.adapter)) for s, r in self._runtimes.items()}
        with self._state_lock:
            if self._quiesced:
                return False
            self._segment_key, self._epoch = key, self._epoch + 1
            for sink, runtime in self._runtimes.items():
                runtime.cursor, runtime.tail_keys = recovered[sink]
                runtime.fsm = initial_fsm(runtime.fsm, runtime.cursor, self._enabled[sink], self._epoch, time.monotonic())
            return True

    def _store_cursor(self, cursor: SinkAckCursor) -> None:
        save_ack_cursor(self._spool_dir, cursor)
        if self._segment_key and same_segment(self._segment_key, cursor.segment_key):
            self._runtimes[cursor.sink].cursor = cursor

    def _batch_cursor(self, sink: SinkName, key: SegmentKey) -> SinkAckCursor | None:
        cursor = self._runtimes[sink].cursor
        return cursor if cursor and same_segment(cursor.segment_key, key) else None

    def _save_ack(self, sink: SinkName, batch: SegmentBatch, events: Sequence[EventRecordLike]) -> None:
        runtime, previous = self._runtimes[sink], self._batch_cursor(sink, batch.segment_key)
        self._store_cursor(SinkAckCursor(
            sink, batch.segment_key, max(previous.offset if previous else 0, batch.end_offset),
            event_key(events[-1]) if events else (previous.last_event_key if previous else ""),
            runtime.fsm.state, runtime.fsm.consecutive_errors, runtime.fsm.next_retry_epoch,
        ))

    def _gap(self, sink: SinkName, key: SegmentKey, dropped: int, reason: str) -> None:
        if any(g.sink is sink and same_segment(g.segment_key, key) and g.reason == reason for g, _, _, _ in read_records(self._spool_dir)):
            return
        append_overflow_gap(self._spool_dir, SinkOverflowGap(sink, key, dropped, time.time(), reason))
        self._runtimes[sink].overflow += dropped

    def _batch_gap(self, sink: SinkName, batch: SegmentBatch, dropped: int, reason: str) -> None:
        cursor = self._batch_cursor(sink, batch.segment_key)
        start = max(batch.start_offset, cursor.offset if cursor else 0)
        suffix = f":{start}:{batch.end_offset}"
        reason = next((g.reason for g, _, _, _ in read_records(self._spool_dir)
                       if g.sink is sink and same_segment(g.segment_key, batch.segment_key)
                       and g.reason.endswith(suffix)), reason + suffix)
        self._gap(sink, batch.segment_key, dropped, reason)

    def _write_sink(self, sink: SinkName, batch: SegmentBatch, ends: Sequence[int]) -> int:
        runtime = self._runtimes[sink]
        with self._state_lock:
            if self._quiesced or runtime.fsm.state is SinkState.DISABLED:
                return 0
            cursor = self._batch_cursor(sink, batch.segment_key)
            events = pending_events(batch.events, ends, cursor, runtime.tail_keys)
            if not events:
                if cursor is None or cursor.offset < batch.end_offset:
                    self._save_ack(sink, batch, events)
                return 0
            if not self._transition(sink, "write").accepted:
                if sink in _SECONDARY and runtime.fsm.state in (SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW):
                    self._transition(sink, "error", overflow=True)
                    self._batch_gap(sink, batch, len(events), "secondary_sink_backoff")
                    self._save_ack(sink, batch, events)
                return 0
            adapter = runtime.adapter
        try:
            written = int(adapter.write_batch(events)) if adapter else -1
        except Exception:
            written = -1  # noqa: BLE001 - isolate sink failure
        return self._finish_write(sink, batch, events, written)

    def _finish_write(self, sink: SinkName, batch: SegmentBatch, events: Sequence[EventRecordLike], written: int) -> int:
        delivered = max(0, min(len(events), written))
        with self._state_lock:
            runtime, success = self._runtimes[sink], delivered == len(events)
            self._transition(sink, "success" if success else "error", overflow=not success and sink in _SECONDARY)
            runtime.tail_keys |= frozenset(key for event in events[:delivered] if (key := event_key(event)))
            if not success and sink in _SECONDARY:
                self._batch_gap(sink, batch, len(events) - delivered, "secondary_sink_lag")
            if success or sink in _SECONDARY:
                self._save_ack(sink, batch, events)
            self._publish()
            return delivered

    def process_batch(self, batch: SegmentBatch, *, epoch: int | None = None) -> int:
        """Deliver DB first, isolating sinks; raise OSError for one durability failure,
        or ExceptionGroup[OSError] for multiple sinks' durability failures.
        """
        with self._write_lock:
            with self._state_lock:
                if self._quiesced or (epoch is not None and epoch != self._epoch):
                    return 0
            if not self._begin_segment(batch.segment_key):
                return 0
            ends, written = _event_ends(self._spool_dir, batch), 0
            errors: list[OSError] = []
            for sink in _ORDER:
                try:
                    result = self._write_sink(sink, batch, ends)
                    if sink is SinkName.DB:
                        written = result
                except OSError as exc:
                    exc.add_note(f"{sink.value} durability failure")
                    errors.append(exc)
                finally:
                    with self._state_lock:
                        self._publish()
            if errors:
                raise errors[0] if len(errors) == 1 else ExceptionGroup("sink durability failures", errors)
            return written

    fanout_batch = process_batch
    def report_overflow(self, sink: SinkName, key: SegmentKey, dropped_events: int, reason: str = "secondary_lag") -> None:
        """Record eviction of any segment without changing the active segment or other sinks."""
        if sink not in _SECONDARY or dropped_events <= 0:
            return
        with self._write_lock:
            stored = load_ack_cursor(self._spool_dir, sink, key)
            with self._state_lock:
                if self._quiesced:
                    return
                runtime = self._runtimes[sink]
                self._gap(sink, key, dropped_events, reason)
                self._transition(sink, "error", overflow=True)
                cursor = self._batch_cursor(sink, key) or stored or SinkAckCursor(sink, key, 0, "", runtime.fsm.state)
                self._store_cursor(replace(cursor, state=runtime.fsm.state,
                                          error_count=runtime.fsm.consecutive_errors, next_retry_epoch=runtime.fsm.next_retry_epoch))
                self._publish()

    def set_enabled(self, enabled: bool) -> None:
        with self._write_lock, self._state_lock:
            if self._quiesced:
                return
            for sink, runtime in self._runtimes.items():
                self._enabled[sink] = enabled and runtime.adapter is not None
                if runtime.adapter:
                    self._transition(sink, "enable" if enabled else "disable")
            self._publish()

    @staticmethod
    def _acquire_before(lock: threading.Lock, deadline: float) -> None:
        if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("quiesce timed out with an in-flight fan-out")

    def quiesce(self, timeout_s: float = 1.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        self._acquire_before(self._state_lock, deadline)
        try:
            if not self._quiesced:
                self._epoch += 1
                self._quiesced = True
                for sink in _ORDER:
                    self._transition(sink, "quiesce")
            self._publish()
        finally:
            self._state_lock.release()
        self._acquire_before(self._write_lock, deadline)
        try:
            self._acquire_before(self._state_lock, deadline)
            try:
                for sink in _ORDER:
                    self._transition(sink, "quiesced")
                self._publish()
            finally:
                self._state_lock.release()
        finally:
            self._write_lock.release()
        return True
