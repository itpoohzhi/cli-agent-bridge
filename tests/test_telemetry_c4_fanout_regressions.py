"""Coordinator snapshot locking and production spool durability regressions."""
from __future__ import annotations

import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from core import telemetry_fanout as module
from core.telemetry_ack_store import load_ack_cursor
from core.telemetry_contracts import EventRecordLike, SegmentKey, SinkAckCursor, SinkName, SinkState
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_spool import SpoolIngester, SpoolWriter, resolve_spool_config
from core.telemetry_spool_ingest import SegmentBatch


class _Sink:
    def __init__(self, sink_name: SinkName) -> None:
        self.sink_name = sink_name
        self.events: list[EventRecordLike] = []

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        self.events.extend(events)
        return len(events)

    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        return frozenset(str(row["event_id"]) for row in self.events[-limit:])


class _Race:
    def __init__(self, fanout: TelemetryFanoutCoordinator, batch: SegmentBatch) -> None:
        self.fanout, self.batch = fanout, batch
        self.start = threading.Barrier(5)
        self.ready = threading.Barrier(5)
        self.disabled, self.quiesced, self.stop = (threading.Event() for _ in range(3))

    def hammer(self) -> None:
        self.start.wait(timeout=5)
        for _ in range(25):
            self.fanout.fanout_batch(self.batch)
        self.ready.wait(timeout=5)
        assert self.disabled.wait(timeout=5)
        for _ in range(100):
            self.fanout.fanout_batch(self.batch)
            assert all(state in (SinkState.DISABLED.value, SinkState.QUIESCING.value,
                                 SinkState.QUIESCED.value)
                       for _, state in self.fanout.get_snapshot().sink_states)

    def toggle(self) -> None:
        self.start.wait(timeout=5)
        for _ in range(25):
            self.fanout.set_enabled(False)
            self.fanout.set_enabled(True)
        self.ready.wait(timeout=5)
        self.fanout.set_enabled(False)
        assert all(state == SinkState.DISABLED.value
                   for _, state in self.fanout.get_snapshot().sink_states)
        self.disabled.set()
        assert self.fanout.quiesce(timeout_s=5)
        self.quiesced.set()
        for _ in range(50):
            self.fanout.set_enabled(True)
            self.fanout.fanout_batch(self.batch)
            self.assert_quiesced()

    def assert_quiesced(self) -> None:
        assert all(state == SinkState.QUIESCED.value
                   for _, state in self.fanout.get_snapshot().sink_states)

    def observe(self) -> None:
        assert self.quiesced.wait(timeout=5)
        self.assert_quiesced()
        while not self.stop.wait(timeout=0.001):
            self.assert_quiesced()

    def run(self) -> None:
        with ThreadPoolExecutor(max_workers=6) as pool:
            observer = pool.submit(self.observe)
            workers = [pool.submit(self.hammer) for _ in range(4)]
            toggler = pool.submit(self.toggle)
            try:
                for future in [*workers, toggler]:
                    future.result(timeout=15)
            finally:
                self.stop.set()
            observer.result(timeout=5)
        self.assert_quiesced()


def test_concurrent_fanout_disable_quiesce_never_republishes_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, usage, cli = (_Sink(sink) for sink in
                      (SinkName.DB, SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL))
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    batch = SegmentBatch(SegmentKey("c4", "sha", 1, 1, "spool-c4.ndjson", 1),
                         ({"event_id": "c4"},), 0, 100)
    publish = fanout._publish
    publications: list[tuple[tuple[str, str], ...]] = []

    def guarded_publish() -> None:
        # Catch an unlocked finally publisher deterministically during the stress run.
        assert fanout._state_lock.locked()
        publish()
        publications.append(fanout.get_snapshot().sink_states)

    monkeypatch.setattr(fanout, "_publish", guarded_publish)
    _Race(fanout, batch).run()
    assert publications


def _spooled_batch(tmp_path: Path) -> tuple[SpoolIngester, SegmentBatch]:
    cfg = resolve_spool_config({"spool_dir": str(tmp_path), "spool_enabled": True,
                               "spool_poison_max_retries": 10})
    writer = SpoolWriter("c4", cfg)
    assert writer.write_event({"event_id": "c4-spooled", "request_id": "c4-request"})
    ingester = SpoolIngester(cfg)
    batches = ingester.read_batch_with_keys()
    assert len(batches) == 1
    return ingester, batches[0]


def _secondary_acks(tmp_path: Path, batch: SegmentBatch, *, persisted: bool) -> None:
    for sink in (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL):
        cursor = load_ack_cursor(str(tmp_path), sink, batch.segment_key)
        if persisted:
            assert cursor is not None and cursor.offset == batch.end_offset
        else:
            assert cursor is None


def test_spool_ingest_survives_multi_sink_durability_errors_and_keeps_db_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingester, batch = _spooled_batch(tmp_path)
    db, usage, cli = (_Sink(sink) for sink in
                      (SinkName.DB, SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL))
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    save = module.save_ack_cursor
    failures: list[ExceptionGroup[OSError]] = []

    def fail_secondary_ack(directory: str, cursor: SinkAckCursor) -> None:
        if cursor.sink is not SinkName.DB:
            raise OSError(f"injected {cursor.sink.value} ACK failure")
        save(directory, cursor)

    def deliver(rows: list[dict[str, object]]) -> int:
        try:
            fanout.fanout_batch(replace(batch, events=tuple(rows)))
        except ExceptionGroup as exc:
            assert len(exc.exceptions) == 2
            assert all(isinstance(error, OSError) for error in exc.exceptions)
            failures.append(exc)
            raise
        return len(rows)

    monkeypatch.setattr(module, "save_ack_cursor", fail_secondary_ack)
    assert ingester.ingest_batches(deliver, 10, max_b=1) == 0
    assert len(failures) == 1 and ingester.status_snapshot()["spool_db_failures"] == 1
    cursor = load_ack_cursor(str(tmp_path), SinkName.DB, batch.segment_key)
    assert cursor is not None and cursor.offset == batch.end_offset
    assert cursor.state is SinkState.ACTIVE
    _secondary_acks(tmp_path, batch, persisted=False)
    monkeypatch.setattr(module, "save_ack_cursor", save)
    assert ingester.ingest_batches(deliver, 10, max_b=1) == 1
    assert len(failures) == 1 and len(db.events) == len(usage.events) == len(cli.events) == 1
    assert load_ack_cursor(str(tmp_path), SinkName.DB, batch.segment_key) == cursor
    _secondary_acks(tmp_path, batch, persisted=True)
