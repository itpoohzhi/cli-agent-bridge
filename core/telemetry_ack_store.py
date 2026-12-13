"""Compact per-sink ACKs and crash-safe GC of only canonically DB-acked segments."""

from __future__ import annotations

import json
import math
import os
import time

from core import telemetry_gap_journal as journal
from core.telemetry_contracts import SegmentKey, SinkAckCursor, SinkName, SinkOverflowGap, SinkState
from core.telemetry_spool_common import list_segments
from core.telemetry_util import as_float, as_int

MAX_ACK_BYTES = 1024
MAX_ACK_TOTAL_BYTES = MAX_ACK_BYTES * len(SinkName)
SPOOL_CAP_BYTES = 32 << 20
GAPS_NAME = journal.GAPS_NAME
_SECONDARY_SINKS = (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL)
type _SegEntry = tuple[str, SegmentKey, int]
type _Pending = tuple[SinkOverflowGap, int, journal.SegmentSnapshot]


def ack_path(spool_dir: str, sink: SinkName) -> str:
    return os.path.join(spool_dir, f"spool_ack_{sink.value}.json")


def _cursor_dict(cursor: SinkAckCursor) -> dict[str, object]:
    return {
        "sink": cursor.sink.value, "segment_key": journal.segment_dict(cursor.segment_key), "offset": cursor.offset,
        "last_event_key": cursor.last_event_key, "state": cursor.state.value, "error_count": cursor.error_count,
        "next_retry_epoch": cursor.next_retry_epoch, "schema_version": cursor.schema_version,
    }


def save_ack_cursor(spool_dir: str, cursor: SinkAckCursor) -> None:
    """Atomically persist one compact cursor, including fsync of its containing directory."""
    body = json.dumps(_cursor_dict(cursor), ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    if len(body) > MAX_ACK_BYTES:
        raise ValueError(f"ACK exceeds {MAX_ACK_BYTES} bytes")
    journal.atomic_write_600(ack_path(spool_dir, cursor.sink), body)


def _read_cursor(spool_dir: str, sink: SinkName) -> SinkAckCursor | None:
    try:
        with open(ack_path(spool_dir, sink), "rb") as fh:
            raw = fh.read(MAX_ACK_BYTES + 1)
        data = None if len(raw) > MAX_ACK_BYTES else json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sink") != sink.value or (stored := journal.segment_from_dict(data.get("segment_key"))) is None:
        return None
    try:
        state, schema = SinkState(data.get("state")), as_int(data.get("schema_version"), -1)
    except (ValueError, TypeError):
        return None
    offset, retry = as_int(data.get("offset"), -1), as_float(data.get("next_retry_epoch"), -1.0)
    if min(offset, schema) < 0 or not math.isfinite(retry) or retry < 0:
        return None
    return SinkAckCursor(
        sink, stored, offset, str(data.get("last_event_key", "")), state, max(0, as_int(data.get("error_count"), 0)), retry, schema,
    )


def _same_segment(left: SegmentKey, right: SegmentKey) -> bool:
    return journal.same_segment(left, right)


def load_ack_cursor(spool_dir: str, sink: SinkName, segment_key: SegmentKey) -> SinkAckCursor | None:
    cursor = _read_cursor(spool_dir, sink)
    return cursor if cursor is not None and _same_segment(cursor.segment_key, segment_key) else None


def resume_offset(spool_dir: str, sink: SinkName, segment_key: SegmentKey) -> int:
    cursor = load_ack_cursor(spool_dir, sink, segment_key)
    return cursor.offset if cursor is not None else 0


def append_overflow_gap(spool_dir: str, gap: SinkOverflowGap) -> None:
    journal.append_journal_gap(spool_dir, gap, cap=SPOOL_CAP_BYTES)


def _cap_bytes(max_files: int, max_file_bytes: int) -> int:
    return max(0, min(SPOOL_CAP_BYTES, max(0, max_files) * max(0, max_file_bytes)))


def _scan_segments(spool_dir: str) -> list[_SegEntry]:
    entries: list[_SegEntry] = []
    for name in list_segments(spool_dir):
        try:
            entries.append((name, *journal.segment_snapshot(spool_dir, name)))
        except OSError:
            continue
    return entries


def _cursor_position(cursor: SinkAckCursor | None, segs: list[_SegEntry]) -> tuple[int | None, int]:
    if cursor is None:
        return None, 0
    acc = 0
    for idx, (_, key, size) in enumerate(segs):
        if _same_segment(key, cursor.segment_key):
            return idx, acc + max(0, min(cursor.offset, size))
        acc += size
    return None, 0


def min_acked_offset(spool_dir: str, *, max_files: int = 8, max_file_bytes: int = 4 << 20) -> int:
    segs = _scan_segments(spool_dir)
    db_idx, db_off = _cursor_position(_read_cursor(spool_dir, SinkName.DB), segs)
    if db_idx is None:
        return 0
    cap = _cap_bytes(max_files, max_file_bytes)
    if sum(size for _, _, size in segs) + journal.journal_bytes(spool_dir) > cap:
        return min(db_off, cap)
    sec_offs = [
        _cursor_position(c, segs)[1]
        for s in _SECONDARY_SINKS
        if (c := _read_cursor(spool_dir, s)) is not None and c.state is not SinkState.DISABLED
    ]
    return min(db_off, cap, *sec_offs)


class UnreadEventsError(OSError):
    """An acknowledged segment could not be audited and must not be evicted."""


def _count_unread_events(path: str, start_offset: int) -> int:
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, start_offset))
            return sum(1 for line in fh if line.strip())
    except OSError as exc:
        raise UnreadEventsError(f"cannot count unread events in {path}") from exc


def _lagging_sinks(spool_dir: str, segs: list[_SegEntry], idx: int) -> list[tuple[SinkName, SinkAckCursor | None, int]]:
    name, _, size = segs[idx]
    path, lagging = os.path.join(spool_dir, name), list[tuple[SinkName, SinkAckCursor | None, int]]()
    for sink in _SECONDARY_SINKS:
        sec = _read_cursor(spool_dir, sink)
        if sec is not None and sec.state is SinkState.DISABLED:
            continue
        sec_idx = _cursor_position(sec, segs)[0]
        if sec is not None and sec_idx is not None and (sec_idx > idx or (sec_idx == idx and sec.offset >= size)):
            continue
        unread_from = sec.offset if sec is not None and sec_idx == idx else 0
        lagging.append((sink, sec, _count_unread_events(path, unread_from)))
    return lagging


def _finish_eviction(spool_dir: str, pending: _Pending, prev: SinkAckCursor | None) -> None:
    gap, size, (key, _) = pending
    save_ack_cursor(spool_dir, SinkAckCursor(
        gap.sink, key, size, prev.last_event_key if prev else "", SinkState.DEGRADED_OVERFLOW,
        (prev.error_count if prev else 0) + 1, prev.next_retry_epoch if prev else 0.0, prev.schema_version if prev else 1,
    ))


def _quarantine_unread_from(sec: SinkAckCursor | None, segs: list[_SegEntry], qkey: SegmentKey, qsize: int) -> int | None:
    if (sec is not None and sec.state is SinkState.DISABLED) or _cursor_position(sec, segs)[0] is not None:
        return None
    if sec is not None and _same_segment(sec.segment_key, qkey):
        return None if sec.offset >= qsize else max(0, sec.offset)
    return 0


def _recover_entry(
    spool_dir: str, segs: list[_SegEntry], entry: tuple[str, journal.SegmentSnapshot], cap: int,
) -> bool:
    name, snap = entry
    qkey, qsize = snap
    matched = [r for r in journal.read_records(spool_dir) if r[2] and _same_segment(r[0].segment_key, qkey)]
    seen = {r[0].sink for r in matched}
    for gap, size, _, _ in matched:
        sec = _read_cursor(spool_dir, gap.sink)
        if _cursor_position(sec, segs)[0] is None:
            prev = sec if sec is not None and _same_segment(sec.segment_key, qkey) else None
            if prev is None or prev.offset < (size or qsize):
                _finish_eviction(spool_dir, (gap, size or qsize, snap), prev)
    qpath = os.path.join(spool_dir, name)
    lagging: list[tuple[SinkName, SinkAckCursor | None, int]] = []
    for s in _SECONDARY_SINKS:
        if s in seen:
            continue
        sec = _read_cursor(spool_dir, s)
        off = _quarantine_unread_from(sec, segs, qkey, qsize)
        if off is not None:
            lagging.append((s, sec, _count_unread_events(qpath, off)))
    gaps = [SinkOverflowGap(s, qkey, d, time.time(), journal.EVICTION_REASON) for s, _, d in lagging]
    for gap in gaps:
        journal.append_journal_gap(spool_dir, gap, cap=cap, segment_size=qsize, pending=True)
    for (_, sec, _), gap in zip(lagging, gaps, strict=True):
        _finish_eviction(spool_dir, (gap, qsize, snap), sec if sec is not None and _same_segment(sec.segment_key, qkey) else None)
    journal.unlink_verified(spool_dir, name, snap)
    return bool(matched or gaps)


def _recover_pending(spool_dir: str, *, cap: int = SPOOL_CAP_BYTES) -> bool:
    """Complete durable intents after a crash; return False if any quarantine file remains."""
    if not (entries := journal.quarantine_entries(spool_dir)):
        return True
    segs, completed, all_recovered = _scan_segments(spool_dir), set[str](), True
    for entry in entries:
        try:
            has_pending = _recover_entry(spool_dir, segs, entry, cap)
        except (OSError, ValueError):
            all_recovered = False
            break
        if has_pending:
            completed.add(entry[1][0].segment_uid)
    if completed:
        journal.compact_journal(spool_dir, cap=cap, completed_uids=completed)
    return all_recovered


def _lagging_cursor(spool_dir: str, sink: SinkName, key: SegmentKey) -> SinkAckCursor | None:
    cursor = _read_cursor(spool_dir, sink)
    return cursor if cursor is not None and _same_segment(cursor.segment_key, key) else None


def _evict(spool_dir: str, segs: list[_SegEntry], idx: int, snapshot: journal.SegmentSnapshot, cap: int) -> str:
    name, key, size = segs[idx]
    lagging = _lagging_sinks(spool_dir, segs, idx)
    for sink, _, dropped in lagging:
        gap = SinkOverflowGap(sink, key, dropped, time.time(), journal.EVICTION_REASON)
        journal.append_journal_gap(spool_dir, gap, cap=cap, segment_size=size, pending=True)
    return journal.quarantine_segment(spool_dir, name, snapshot)


def _finish_pending(spool_dir: str, key: SegmentKey, size: int) -> None:
    records = journal.read_records(spool_dir)
    for sink in _SECONDARY_SINKS:
        pending = next((r for r in records if r[2] and r[0].sink is sink and _same_segment(r[0].segment_key, key)), None)
        if pending is not None:
            _finish_eviction(spool_dir, (pending[0], size, (key, size)), _lagging_cursor(spool_dir, sink, key))


def prune_db_acked_segments(spool_dir: str, *, max_files: int = 8, max_file_bytes: int = 4 << 20) -> int:
    """Evict only the DB-acked prefix, with durable intents and verified quarantine before unlink."""
    cap = _cap_bytes(max_files, max_file_bytes)
    if not _recover_pending(spool_dir, cap=cap):
        return 0
    db_cursor = _read_cursor(spool_dir, SinkName.DB)
    segs = _scan_segments(spool_dir) if db_cursor is not None else []
    db_idx = _cursor_position(db_cursor, segs)[0]
    remaining = sum(size for _, _, size in segs) + journal.journal_bytes(spool_dir)
    if db_cursor is None or db_idx is None or remaining <= cap:
        return 0
    deleted, completed = 0, set[str]()
    for idx, (name, key, size) in enumerate(segs):
        if remaining <= cap or idx > db_idx or (idx == db_idx and db_cursor.offset < size):
            break
        try:
            snapshot = journal.segment_snapshot(spool_dir, name)
            if not journal.same_snapshot(snapshot, (key, size)):
                break
            quarantine = _evict(spool_dir, segs, idx, snapshot, cap)
            _finish_pending(spool_dir, key, size)
            journal.unlink_verified(spool_dir, os.path.basename(quarantine), snapshot)
        except (OSError, ValueError):
            break
        completed.add(key.segment_uid)
        remaining -= size
        deleted += 1
    journal.compact_journal(spool_dir, cap=cap, completed_uids=completed)
    return deleted


__all__ = [
    "GAPS_NAME", "MAX_ACK_BYTES", "MAX_ACK_TOTAL_BYTES", "SPOOL_CAP_BYTES", "UnreadEventsError", "ack_path",
    "append_overflow_gap", "load_ack_cursor", "min_acked_offset", "prune_db_acked_segments", "resume_offset", "save_ack_cursor",
]
