"""Fan-out isolation, durability, recovery and quiesce regressions."""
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
        self.sink_name, self.failing = name, failing
        self.events: list[EventRecordLike] = []

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        if self.failing:
            return 0
        self.events.extend(events)
        return len(events)

    def recover_tail_keys(self, limit: int) -> frozenset[str]:
        return frozenset(_ids(self.events[-limit:])) if limit > 0 else frozenset()


class _BlockingSink(_Sink):
    def __init__(self) -> None:
        super().__init__(SinkName.DB)
        self.entered, self.release = threading.Event(), threading.Event()

    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        self.entered.set()
        if not self.release.wait(timeout=2.0):
            raise TimeoutError("test sink was not released")
        return super().write_batch(events)


def _rows(prefix: str, count: int = 2) -> list[dict[str, object]]:
    return [{"event_id": f"{prefix}-{idx}", "request_id": f"req-{prefix}-{idx}"} for idx in range(count)]


def _batch(rows: Sequence[EventRecordLike], uid: str = "segment") -> SegmentBatch:
    key = SegmentKey(uid, f"sha-{uid}", 1, 1, f"spool-{uid}.ndjson", 1)
    return SegmentBatch(key, tuple(dict(row) for row in rows), 0, len(rows) * 100)


def _ids(events: Sequence[EventRecordLike]) -> list[str]:
    return [key for event in events if (key := module.event_key(event))]


def _states(snapshot: MetricsSnapshot) -> dict[str, str]:
    return dict(snapshot.sink_states)


def test_clm03_lagging_usage_is_isolated_without_db_or_cli_loss(tmp_path: Path) -> None:
    db, usage, cli = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL, failing=True), _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    rows = _rows("clm03")
    batch = _batch(rows)
    assert fanout.process_batch(batch) == len(rows)
    snapshot = fanout.get_snapshot()
    assert _states(snapshot) == {"db": "active", "usage_jsonl": "degraded_overflow", "cli_usage_jsonl": "active"}
    assert dict(snapshot.sink_overflow_counts)["usage_jsonl"] == len(rows)
    assert _ids(db.events) == _ids(cli.events) == _ids(rows)
    cursor = load_ack_cursor(str(tmp_path), SinkName.DB, batch.segment_key)
    assert cursor is not None and cursor.offset == batch.end_offset and cursor.state is SinkState.ACTIVE
    journal = tmp_path / "sink_overflow_gaps.jsonl"
    gaps = [json.loads(line) for line in journal.read_text().splitlines()]
    assert len(gaps) == 1 and gaps[0]["sink"] == "usage_jsonl"
    assert gaps[0]["dropped_events"] == len(rows) and gaps[0]["reason"] == "secondary_sink_lag:0:200"
    assert journal.stat().st_mode & 0o777 == 0o600


def test_clm04_tail_recovery_replays_without_duplicates(tmp_path: Path) -> None:
    usage, cli = _Sink(SinkName.USAGE_JSONL), _Sink(SinkName.CLI_USAGE_JSONL)
    first = TelemetryFanoutCoordinator(str(tmp_path), None, usage, cli)
    original = _rows("tail")
    assert first.process_batch(_batch(original)) == 0
    assert _ids(usage.events) == _ids(cli.events) == _ids(original)
    for sink in (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL):
        (tmp_path / f"spool_ack_{sink.value}.json").unlink()
    restarted = TelemetryFanoutCoordinator(str(tmp_path), None, usage, cli)
    replay = _rows("tail", count=3)
    batch = _batch(replay)
    assert restarted.process_batch(batch) == 0
    assert _ids(usage.events) == _ids(cli.events) == _ids(replay)
    for sink in (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL):
        cursor = load_ack_cursor(str(tmp_path), sink, batch.segment_key)
        assert cursor is not None and cursor.offset == batch.end_offset


def test_clm06_quiesce_is_bounded_and_blocks_later_writes(tmp_path: Path) -> None:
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
    assert snapshot.schema_version == "1.0" and _ids(db.events) == _ids(rows)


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
    assert _ids(usage.events) == _ids(db.events) == _ids(rows)


@pytest.mark.parametrize("failure", ["append_overflow_gap", "save_ack_cursor"])
def test_gap_precedes_durable_ack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    usage, cli = _Sink(SinkName.USAGE_JSONL, failing=True), _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), None, usage, cli)
    batch = _batch(_rows("durable"))
    original = getattr(module, failure)
    def fail(directory: str, value: object) -> None:
        if getattr(value, "sink") is SinkName.USAGE_JSONL:
            raise PermissionError("injected persistence failure")
        original(directory, value)
    with monkeypatch.context() as patch:
        patch.setattr(module, failure, fail)
        with pytest.raises(OSError, match="injected"):
            fanout.process_batch(batch)
    assert _ids(cli.events) == _ids(batch.events)
    assert fanout._runtimes[SinkName.USAGE_JSONL].cursor is None
    assert load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, batch.segment_key) is None
    assert _states(fanout.get_snapshot())["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
    journal = tmp_path / "sink_overflow_gaps.jsonl"
    assert journal.exists() is (failure == "save_ack_cursor")
    restarted = TelemetryFanoutCoordinator(str(tmp_path), None, usage)
    restarted.process_batch(batch)
    assert load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, batch.segment_key) is not None
    assert len(journal.read_text().splitlines()) == 1


@pytest.mark.parametrize("backoff", [False, True])
def test_monotonic_backoff_accounts_for_every_skipped_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backoff: bool) -> None:
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    db, usage = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL, failing=True)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage)
    rows = _rows("backoff", 3)
    fanout.process_batch(_batch(rows[:1]))
    if backoff:
        runtime = fanout._runtimes[SinkName.USAGE_JSONL]
        runtime.fsm = module.transition(runtime.fsm, module.SinkFsmEvent("disable", fanout.epoch, now[0])).next_snapshot
        fanout.set_enabled(True)
        fanout._transition(SinkName.USAGE_JSONL, "error")
    usage.failing = False
    monkeypatch.setattr(module.time, "time", lambda: 1.0)
    now[0] = 100.1
    fanout.process_batch(_batch(rows[:2]))
    assert not usage.events
    assert _states(fanout.get_snapshot())["usage_jsonl"] == SinkState.DEGRADED_OVERFLOW.value
    now[0] = fanout._runtimes[SinkName.USAGE_JSONL].fsm.next_retry_epoch + 0.1
    monkeypatch.setattr(module.time, "time", lambda: 9999999999.0)
    fanout.process_batch(_batch(rows))
    assert _ids(usage.events) == _ids(rows[2:])
    assert _states(fanout.get_snapshot())["usage_jsonl"] == SinkState.ACTIVE.value
    gaps = [json.loads(line) for line in (tmp_path / "sink_overflow_gaps.jsonl").read_text().splitlines()]
    assert sum(gap["dropped_events"] for gap in gaps) == 2
    assert dict(fanout.get_snapshot().sink_overflow_counts)["usage_jsonl"] == 2
    assert _ids(db.events) == _ids(rows)


@pytest.mark.parametrize("recovering", [False, True])
def test_quiesce_deadline_and_failed_inflight_completion(tmp_path: Path, recovering: bool) -> None:
    usage = _BlockingSink()
    usage.sink_name, usage.failing = SinkName.USAGE_JSONL, True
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


@pytest.mark.parametrize("disabled", [False, True])
def test_old_segment_overflow_preserves_healthy_runtimes(tmp_path: Path, disabled: bool) -> None:
    db, usage, cli = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL), _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    old, batch = _batch(_rows("old", 3), "A"), _batch(_rows("current"), "B")
    fanout.process_batch(old)
    if disabled:
        fanout.set_enabled(False)
    fanout.process_batch(batch)
    before = [(fanout._runtimes[s].fsm, fanout._runtimes[s].cursor) for s in SinkName if s is not SinkName.USAGE_JSONL]
    cursor, epoch = fanout._runtimes[SinkName.USAGE_JSONL].cursor, fanout.epoch
    fanout.report_overflow(SinkName.USAGE_JSONL, old.segment_key, 10)
    assert fanout.epoch == epoch and fanout._segment_key == batch.segment_key
    assert fanout._runtimes[SinkName.USAGE_JSONL].cursor == cursor
    assert before == [(fanout._runtimes[s].fsm, fanout._runtimes[s].cursor) for s in SinkName if s is not SinkName.USAGE_JSONL]
    stored = load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, old.segment_key)
    expected = SinkState.DISABLED if disabled else SinkState.DEGRADED_OVERFLOW
    assert stored is not None and stored.offset == (old.end_offset if disabled else 0) and stored.state is expected
    assert _states(fanout.get_snapshot())["usage_jsonl"] == expected.value
    if disabled:
        fanout.set_enabled(True)
        fanout.process_batch(batch)
        assert _ids(usage.events) == _ids(old.events) + _ids(batch.events)


@pytest.mark.parametrize("result", [-1, 99, "exception"])
def test_db_invalid_count_and_exception_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: int | str) -> None:
    rows, delivered = _rows("invalid", 3), []
    def write(events: Sequence[EventRecordLike]) -> int:
        if result == "exception":
            raise RuntimeError("adapter failure")
        if result == -1:
            return -1
        delivered.extend(events)
        return int(result)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), write)
    batch = _batch(rows)
    assert fanout.process_batch(batch) == (3 if result == 99 else 0)
    runtime = fanout._runtimes[SinkName.DB]
    if result != 99:
        assert runtime.cursor is None and not runtime.tail_keys
        assert runtime.fsm.state is SinkState.RETRY_BACKOFF
        monkeypatch.setattr(module.time, "monotonic", lambda: runtime.fsm.next_retry_epoch + 1)
        result = 3
        assert fanout.process_batch(batch) == 3
    assert _ids(delivered) == _ids(rows)
    assert not (tmp_path / "sink_overflow_gaps.jsonl").exists()


def test_db_ack_failure_preserves_fanout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, usage, cli = _Sink(SinkName.DB), _Sink(SinkName.USAGE_JSONL), _Sink(SinkName.CLI_USAGE_JSONL)
    fanout = TelemetryFanoutCoordinator(str(tmp_path), db, usage, cli)
    save = module.save_ack_cursor
    def fail(directory: str, cursor: module.SinkAckCursor) -> None:
        if cursor.sink is SinkName.DB:
            raise PermissionError("DB ACK")
        save(directory, cursor)
    monkeypatch.setattr(module, "save_ack_cursor", fail)
    batch = _batch(_rows("ack"))
    with pytest.raises(PermissionError, match="DB ACK"):
        fanout.process_batch(batch)
    assert _ids(db.events) == _ids(usage.events) == _ids(cli.events) == _ids(batch.events)
    assert fanout._runtimes[SinkName.DB].cursor is None
    assert load_ack_cursor(str(tmp_path), SinkName.DB, batch.segment_key) is None
