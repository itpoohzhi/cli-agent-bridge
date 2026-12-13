"""W07F: контрактные тесты fan-out координатора (CLM-03/04/06)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
    assert gaps[0]["reason"] == "secondary_sink_lag"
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
