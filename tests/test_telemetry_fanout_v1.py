"""W07F: контрактные тесты fan-out координатора (CLM-03/04/06)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core import telemetry_fanout as module

from core.telemetry_ack_store import load_ack_cursor
from core.telemetry_contracts import EventRecordLike, MetricsSnapshot, SegmentKey, SinkName, SinkState
from core.telemetry_fanout import TelemetryFanoutCoordinator
from core.telemetry_spool_ingest import SegmentBatch


class _Sink:
    def __init__(self, name: SinkName, *, failing: bool = False) -> None:
        self.sink_name = name
        self.events: list[EventRecordLike] = []
        self.failing = failing

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        if self.failing:
            return 0
        self.events.extend(events)
        return len(events)

    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        if limit <= 0:
            return frozenset()
        return frozenset(key for event in self.events[-limit:] if (key := _event_id(event)))


class _BlockingSink(_Sink):
    def __init__(self) -> None:
        super().__init__(SinkName.DB)
        self.entered = threading.Event()
        self.release = threading.Event()

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        self.entered.set()
        if not self.release.wait(timeout=2.0):
            raise TimeoutError("test sink was not released")
        return super().write_batch(events)


def _event_id(event: EventRecordLike) -> str:
    for name in ("event_id", "_spool_id", "request_id"):
        value = event.get(name)
        if isinstance(value, str) and value:
            return value
    return ""


def _rows(prefix: str, count: int = 2) -> list[dict[str, object]]:
    return [
        {"event_id": f"{prefix}-{idx}", "request_id": f"req-{prefix}-{idx}"}
        for idx in range(count)
    ]


def _batch(rows: Sequence[EventRecordLike], uid: str = "segment") -> SegmentBatch:
    key = SegmentKey(uid, f"sha-{uid}", 1, 1, f"spool-{uid}.ndjson", 1)
    return SegmentBatch(key, tuple(dict(row) for row in rows), 0, len(rows) * 100)


def _ids(events: Sequence[EventRecordLike]) -> list[str]:
    return [key for event in events if (key := _event_id(event))]


def _states(snapshot: MetricsSnapshot) -> dict[str, str]:
    return dict(snapshot.sink_states)


def test_clm03_lagging_usage_is_isolated_without_db_or_cli_loss(tmp_path: Path) -> None:
    """CLM-03: отказ usage_jsonl не теряет события DB и cli_usage_jsonl."""
    db = _Sink(SinkName.DB)
    usage = _Sink(SinkName.USAGE_JSONL, failing=True)
    cli = _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    rows = _rows("clm03")
    batch = _batch(rows)

    assert fanout.process_batch(batch) == len(rows)
    snapshot = fanout.get_snapshot()
    states = _states(snapshot)
    assert states["db"] == SinkState.ACTIVE.value
    assert states["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
    assert states["cli_usage_jsonl"] == SinkState.ACTIVE.value
    assert dict(snapshot.sink_overflow_counts)["usage_jsonl"] == len(rows)
    assert _ids(db.events) == _ids(rows)
    assert _ids(cli.events) == _ids(rows)
    cursor = load_ack_cursor(str(tmp_path), SinkName.DB, batch.segment_key)
    assert cursor is not None and cursor.offset == batch.end_offset
    assert cursor.state is SinkState.ACTIVE

    journal = tmp_path / "sink_overflow_gaps.jsonl"
    gaps = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert len(gaps) == 1
    assert gaps[0]["sink"] == "usage_jsonl"
    assert gaps[0]["dropped_events"] == len(rows)
    assert gaps[0]["reason"] == "secondary_sink_lag:0:200"
    assert journal.stat().st_mode & 0o777 == 0o600


def test_clm04_tail_recovery_replays_without_duplicates(tmp_path: Path) -> None:
    """CLM-04: после потери ACK хвост JSONL подавляет повторную доставку."""
    usage = _Sink(SinkName.USAGE_JSONL)
    cli = _Sink(SinkName.CLI_USAGE_JSONL)
    first = TelemetryFanoutCoordinator(str(tmp_path), None, usage, cli)
    original = _rows("tail")
    assert first.process_batch(_batch(original)) == 0
    assert _ids(usage.events) == _ids(original)
    assert _ids(cli.events) == _ids(original)
    for sink in (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL):
        (tmp_path / f"spool_ack_{sink.value}.json").unlink()

    restarted = TelemetryFanoutCoordinator(str(tmp_path), None, usage, cli)
    replay = _rows("tail", count=3)
    batch = _batch(replay)
    assert restarted.process_batch(batch) == 0
    expected = _ids(replay)
    assert _ids(usage.events) == expected
    assert _ids(cli.events) == expected
    for sink in (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL):
        cursor = load_ack_cursor(str(tmp_path), sink, batch.segment_key)
        assert cursor is not None and cursor.offset == batch.end_offset


def test_clm06_quiesce_is_bounded_and_blocks_later_writes(tmp_path: Path) -> None:
    """CLM-06: quiesce укладывается в секунду и закрывает последующие записи."""
    db = _Sink(SinkName.DB)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db)
    rows = _rows("before-quiesce")
    assert fanout.process_batch(_batch(rows)) == len(rows)

    started = time.monotonic()
    assert fanout.quiesce(timeout_s=1.0) is True
    assert time.monotonic() - started <= 1.0
    assert fanout.process_batch(_batch(_rows("after-quiesce"), uid="next")) == 0
    assert _ids(db.events) == _ids(rows)
    assert _states(fanout.get_snapshot())["db"] == SinkState.QUIESCED.value


def test_clm06_snapshot_is_available_during_inflight_write(tmp_path: Path) -> None:
    """CLM-06: get_snapshot не ждёт заблокированный write_batch."""
    db = _BlockingSink()
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db)
    rows = _rows("inflight")
    with ThreadPoolExecutor(max_workers=2) as pool:
        write_future = pool.submit(fanout.process_batch, _batch(rows))
        assert db.entered.wait(timeout=1.0)
        read_future = pool.submit(fanout.get_snapshot)
        try:
            snapshot = read_future.result(timeout=0.2)
        finally:
            db.release.set()
        assert write_future.result(timeout=1.0) == len(rows)
    assert snapshot.schema_version == "1.0"
    assert _ids(db.events) == _ids(rows)


def test_enabled_survives_segments_and_partial_ack(tmp_path: Path) -> None:
    db, usage = _Sink(SinkName.DB, failing=True), _Sink(SinkName.USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage)
    rows = _rows("expanded")
    fanout.process_batch(_batch(rows[:1]))
    db.failing = False
    fanout.set_enabled(False)
    fanout.process_batch(_batch(rows, "disabled"))
    assert len(usage.events) == 1 and not db.events
    fanout.set_enabled(True)
    fanout.process_batch(_batch(rows))
    assert _ids(usage.events) == _ids(rows)
    assert _ids(db.events) == _ids(rows)


@pytest.mark.parametrize("failure", ["append_overflow_gap", "save_ack_cursor"])
def test_gap_precedes_durable_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    usage = _Sink(SinkName.USAGE_JSONL, failing=True)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), None, usage)
    batch = _batch(_rows("durable"))
    def fail(*args: object) -> None:
        raise OSError("injected persistence failure")
    with monkeypatch.context() as patch:
        patch.setattr(module, failure, fail)
        with pytest.raises(OSError, match="injected"):
            fanout.process_batch(batch)
    assert fanout._runtimes[SinkName.USAGE_JSONL].cursor is None
    assert load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, batch.segment_key) is None
    journal = tmp_path / "sink_overflow_gaps.jsonl"
    assert journal.exists() is (failure == "save_ack_cursor")
    restarted = TelemetryFanoutCoordinator(str(tmp_path), None, usage)
    restarted.process_batch(batch)
    assert load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, batch.segment_key) is not None
    assert len(journal.read_text().splitlines()) == 1


def test_monotonic_backoff_accounts_for_every_skipped_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    db, usage = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL, failing=True)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage)
    rows = _rows("backoff", 3)
    fanout.process_batch(_batch(rows[:1]))
    usage.failing = False
    monkeypatch.setattr(module.time, "time", lambda: 1.0)
    now[0] = 100.1
    fanout.process_batch(_batch(rows[:2]))
    assert not usage.events
    now[0] = 100.6
    monkeypatch.setattr(module.time, "time", lambda: 9999999999.0)
    fanout.process_batch(_batch(rows))
    assert _ids(usage.events) == _ids(rows[2:])
    gaps = [json.loads(line) for line in (tmp_path / "sink_overflow_gaps.jsonl").read_text().splitlines()]
    assert sum(gap["dropped_events"] for gap in gaps) == 2
    assert dict(fanout.get_snapshot().sink_overflow_counts)["usage_jsonl"] == 2
    assert _ids(db.events) == _ids(rows)


@pytest.mark.parametrize("recovering", [False, True])
def test_quiesce_deadline_and_failed_inflight_completion(tmp_path: Path, recovering: bool) -> None:
    usage = _BlockingSink()
    usage.sink_name = SinkName.USAGE_JSONL
    usage.failing = True
    if recovering:
        def recover(limit: int) -> frozenset[str]:
            usage.entered.set()
            assert usage.release.wait(2.0)
            return frozenset()
        usage.recover_tail_keys = recover
    fanout = TelemetryFanoutCoordinator(str(tmp_path), None, usage)
    batch = _batch(_rows("quiescing"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(fanout.process_batch, batch)
        assert usage.entered.wait(1.0)
        try:
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                fanout.quiesce(0.01)
            assert time.monotonic() - started < 0.3
            assert set(_states(fanout.get_snapshot()).values()) == {SinkState.QUIESCING.value}
        finally:
            usage.release.set()
        writer.result(1.0)
    assert fanout.quiesce(0.2)
    assert set(_states(fanout.get_snapshot()).values()) == {SinkState.QUIESCED.value}
    cursor = load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, batch.segment_key)
    if not recovering:
        assert cursor is not None and cursor.offset == batch.end_offset
        assert json.loads((tmp_path / "sink_overflow_gaps.jsonl").read_text())["dropped_events"] == 2
    else:
        assert cursor is None


def test_old_segment_overflow_preserves_healthy_runtimes(tmp_path: Path) -> None:
    db, usage, cli = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL), _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    batch = _batch(_rows("current"), "B")
    fanout.process_batch(batch)
    before = [(fanout._runtimes[s].fsm, fanout._runtimes[s].cursor) for s in (SinkName.DB, SinkName.CLI_USAGE_JSONL)]
    epoch = fanout.epoch
    fanout.report_overflow(SinkName.USAGE_JSONL, _batch([], "A").segment_key, 10)
    assert fanout.epoch == epoch and fanout._segment_key == batch.segment_key
    assert before == [(fanout._runtimes[s].fsm, fanout._runtimes[s].cursor) for s in (SinkName.DB, SinkName.CLI_USAGE_JSONL)]
    assert _states(fanout.get_snapshot())["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
    assert fanout._runtimes[SinkName.USAGE_JSONL].fsm.consecutive_errors == 1
