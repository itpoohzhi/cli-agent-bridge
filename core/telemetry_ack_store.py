"""Компактные per-sink ACK телеметрии и GC сегментов только по каноническому db-ACK (CLM-02/03/04)."""

from __future__ import annotations

import json
import math
import os
import tempfile
import time

from core.telemetry_contracts import SegmentKey, SinkAckCursor, SinkName, SinkOverflowGap, SinkState
from core.telemetry_spool_common import build_segment_key, list_segments, write_600
from core.telemetry_util import as_float, as_int

MAX_ACK_BYTES = 1024
MAX_ACK_TOTAL_BYTES = MAX_ACK_BYTES * len(SinkName)
SPOOL_CAP_BYTES = 32 << 20
GAPS_NAME = "sink_overflow_gaps.jsonl"
_SECONDARY_SINKS = (SinkName.USAGE_JSONL, SinkName.CLI_USAGE_JSONL)
_SegEntry = tuple[str, SegmentKey, int]


def ack_path(spool_dir: str, sink: SinkName) -> str:
    """Путь отдельного ACK-файла синка (стабильное публичное имя)."""
    return os.path.join(spool_dir, f"spool_ack_{sink.value}.json")


def _segment_dict(key: SegmentKey) -> dict[str, str | int]:
    return {
        "segment_uid": key.segment_uid, "first_line_sha256": key.first_line_sha256,
        "created_ns": key.created_ns, "inode": key.inode, "rel_path": key.rel_path, "dev": key.dev,
    }


def _cursor_dict(cursor: SinkAckCursor) -> dict[str, object]:
    return {
        "sink": cursor.sink.value, "segment_key": _segment_dict(cursor.segment_key),
        "offset": cursor.offset, "last_event_key": cursor.last_event_key,
        "state": cursor.state.value, "error_count": cursor.error_count,
        "next_retry_epoch": cursor.next_retry_epoch, "schema_version": cursor.schema_version,
    }


def save_ack_cursor(spool_dir: str, cursor: SinkAckCursor) -> None:
    """Атомарно сохранить один компактный курсор; превышение 1024 B отклоняется."""
    path = ack_path(spool_dir, cursor.sink)
    body = json.dumps(_cursor_dict(cursor), ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_ACK_BYTES:
        raise ValueError(f"ACK exceeds {MAX_ACK_BYTES} bytes")
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=spool_dir)
    try:
        with os.fdopen(tmp_fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _segment_from_dict(value: object) -> SegmentKey | None:
    if not isinstance(value, dict):
        return None
    uid, digest = value.get("segment_uid"), value.get("first_line_sha256")
    created_ns, inode = as_int(value.get("created_ns"), -1), as_int(value.get("inode"), -1)
    if not isinstance(uid, str) or not isinstance(digest, str) or min(created_ns, inode) < 0:
        return None
    rel_path, dev = value.get("rel_path", ""), as_int(value.get("dev"), 0)
    return SegmentKey(uid, digest, created_ns, inode, str(rel_path), max(0, dev))


def _read_cursor(spool_dir: str, sink: SinkName) -> SinkAckCursor | None:
    try:
        with open(ack_path(spool_dir, sink), "rb") as fh:
            raw = fh.read(MAX_ACK_BYTES + 1)
        if len(raw) > MAX_ACK_BYTES:
            return None
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sink") != sink.value:
        return None
    stored = _segment_from_dict(data.get("segment_key"))
    if stored is None:
        return None
    try:
        state, schema = SinkState(data.get("state")), as_int(data.get("schema_version"), -1)
    except (ValueError, TypeError):
        return None
    offset, retry = as_int(data.get("offset"), -1), as_float(data.get("next_retry_epoch"), -1.0)
    if min(offset, schema) < 0 or not math.isfinite(retry) or retry < 0:
        return None
    return SinkAckCursor(
        sink, stored, offset, str(data.get("last_event_key", "")), state,
        max(0, as_int(data.get("error_count"), 0)), retry, schema,
    )


def _same_segment(left: SegmentKey, right: SegmentKey) -> bool:
    return left.segment_uid == right.segment_uid and left.first_line_sha256 == right.first_line_sha256


def load_ack_cursor(spool_dir: str, sink: SinkName, segment_key: SegmentKey) -> SinkAckCursor | None:
    """Прочитать ACK только при совпадении segment_uid и first_line_sha256 (CLM-04)."""
    cursor = _read_cursor(spool_dir, sink)
    return cursor if cursor is not None and _same_segment(cursor.segment_key, segment_key) else None


def resume_offset(spool_dir: str, sink: SinkName, segment_key: SegmentKey) -> int:
    """Продолжить с offset только для того же сегмента, иначе безопасный ноль."""
    cursor = load_ack_cursor(spool_dir, sink, segment_key)
    return cursor.offset if cursor is not None else 0


def append_overflow_gap(spool_dir: str, gap: SinkOverflowGap) -> None:
    """Добавить одну JSONL-запись о вытеснении вторичного синка с правами 0600."""
    payload = {
        "sink": gap.sink.value, "segment_key": _segment_dict(gap.segment_key),
        "dropped_events": gap.dropped_events, "detected_ts_epoch": gap.detected_ts_epoch, "reason": gap.reason,
    }
    raw = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    write_600(os.path.join(spool_dir, GAPS_NAME), (raw + "\n").encode("utf-8"), append=True)


def _cap_bytes(max_files: int, max_file_bytes: int) -> int:
    return max(0, min(SPOOL_CAP_BYTES, max(0, max_files) * max(0, max_file_bytes)))


def _scan_segments(spool_dir: str) -> list[_SegEntry]:
    entries: list[_SegEntry] = []
    for name in list_segments(spool_dir):
        try:
            entries.append((name, build_segment_key(spool_dir, name), os.stat(os.path.join(spool_dir, name)).st_size))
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
    """Минимальный подтверждённый offset с приоритетом db и ограничением по cap (CLM-03)."""
    segs = _scan_segments(spool_dir)
    db_idx, db_off = _cursor_position(_read_cursor(spool_dir, SinkName.DB), segs)
    if db_idx is None:
        return 0
    cap = _cap_bytes(max_files, max_file_bytes)
    if sum(size for _, _, size in segs) > cap:
        return min(db_off, cap)
    sec_offs = [
        _cursor_position(c, segs)[1]
        for s in _SECONDARY_SINKS
        if (c := _read_cursor(spool_dir, s)) is not None and c.state is not SinkState.DISABLED
    ]
    return min(db_off, cap, *sec_offs)


def _count_unread_events(path: str, start_offset: int) -> int:
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, start_offset))
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


def _lagging_sinks(spool_dir: str, segs: list[_SegEntry], idx: int) -> list[tuple[SinkName, SinkAckCursor | None, int]]:
    name, _, size = segs[idx]
    path = os.path.join(spool_dir, name)
    lagging: list[tuple[SinkName, SinkAckCursor | None, int]] = []
    for sink in _SECONDARY_SINKS:
        sec = _read_cursor(spool_dir, sink)
        if sec is not None and sec.state is SinkState.DISABLED:
            continue
        sec_idx = _cursor_position(sec, segs)[0]
        if sec is not None and sec_idx is not None and (sec_idx > idx or (sec_idx == idx and sec.offset >= size)):
            continue
        unread_from = sec.offset if (sec is not None and sec_idx == idx) else 0
        lagging.append((sink, sec, _count_unread_events(path, unread_from)))
    return lagging


def _advance_lagging_sinks(
    spool_dir: str, key: SegmentKey, size: int, lagging: list[tuple[SinkName, SinkAckCursor | None, int]]
) -> None:
    now = time.time()
    for sink, prev, dropped in lagging:
        append_overflow_gap(spool_dir, SinkOverflowGap(sink, key, dropped, now, "db_acked_segment_evicted"))
        save_ack_cursor(
            spool_dir,
            SinkAckCursor(
                sink, key, size, prev.last_event_key if prev else "", SinkState.DEGRADED_OVERFLOW,
                (prev.error_count if prev else 0) + 1, prev.next_retry_epoch if prev else 0.0,
                prev.schema_version if prev else 1,
            ),
        )


def prune_db_acked_segments(spool_dir: str, *, max_files: int = 8, max_file_bytes: int = 4 << 20) -> int:
    """GC только db-подтверждённого префикса до cap; отставшие вторичные синки получают gap."""
    db_cursor = _read_cursor(spool_dir, SinkName.DB)
    segs = _scan_segments(spool_dir) if db_cursor is not None else []
    db_idx = _cursor_position(db_cursor, segs)[0]
    cap, remaining = _cap_bytes(max_files, max_file_bytes), sum(size for _, _, size in segs)
    if db_cursor is None or db_idx is None or remaining <= cap:
        return 0
    deleted = 0
    for idx, (name, key, size) in enumerate(segs):
        if remaining <= cap or idx > db_idx or (idx == db_idx and db_cursor.offset < size):
            break
        lagging = _lagging_sinks(spool_dir, segs, idx)
        try:
            os.unlink(os.path.join(spool_dir, name))
        except OSError:
            break
        _advance_lagging_sinks(spool_dir, key, size, lagging)
        remaining -= size
        deleted += 1
    return deleted


__all__ = [
    "GAPS_NAME", "MAX_ACK_BYTES", "MAX_ACK_TOTAL_BYTES", "SPOOL_CAP_BYTES",
    "ack_path", "append_overflow_gap", "load_ack_cursor", "min_acked_offset",
    "prune_db_acked_segments", "resume_offset", "save_ack_cursor",
]
