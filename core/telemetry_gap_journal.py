"""Durable bounded overflow-gap journal and verified segment identity helpers."""

from __future__ import annotations

import errno
import json
import math
import os
import tempfile
import threading
import uuid
from contextlib import suppress

from core.telemetry_contracts import SegmentKey, SinkName, SinkOverflowGap
from core.telemetry_spool_common import build_segment_key
from core.telemetry_util import as_float, as_int

GAPS_NAME = "sink_overflow_gaps.jsonl"
EVICTION_REASON = "db_acked_segment_evicting"
EVICTED_REASON = "db_acked_segment_evicted"
SUMMARY_REASON = "compacted_summary"
QUARANTINE_PREFIX = ".ack-evict-"
_JOURNAL_LIMIT = 256 << 10
_LOCK = threading.RLock()
type GapRecord = tuple[SinkOverflowGap, int, bool, int]
type SegmentSnapshot = tuple[SegmentKey, int]


def _fsync_dir(path: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if os.name == "nt" or exc.errno in (errno.EINVAL, errno.ENOTSUP):
            return
        raise
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_600(path: str, body: bytes) -> None:
    parent = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fd, 0o600)
            fh.write(body)
            fh.flush()
            os.fsync(fd)
        os.replace(tmp, path)
        _fsync_dir(parent)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp)


def segment_dict(key: SegmentKey) -> dict[str, str | int]:
    return {"segment_uid": key.segment_uid, "first_line_sha256": key.first_line_sha256, "created_ns": key.created_ns, "inode": key.inode, "rel_path": key.rel_path, "dev": key.dev}


def segment_from_dict(value: object) -> SegmentKey | None:
    if not isinstance(value, dict):
        return None
    uid, digest = value.get("segment_uid"), value.get("first_line_sha256")
    created_ns, inode = as_int(value.get("created_ns"), -1), as_int(value.get("inode"), -1)
    if not isinstance(uid, str) or not isinstance(digest, str) or min(created_ns, inode) < 0:
        return None
    return SegmentKey(uid, digest, created_ns, inode, str(value.get("rel_path", "")), max(0, as_int(value.get("dev"), 0)))


def same_segment(left: SegmentKey, right: SegmentKey) -> bool:
    return left.segment_uid == right.segment_uid and left.first_line_sha256 == right.first_line_sha256


def segment_snapshot(spool_dir: str, name: str) -> SegmentSnapshot:
    key = build_segment_key(spool_dir, name)
    st = os.stat(os.path.join(spool_dir, name))
    if (st.st_dev, st.st_ino) != (key.dev, key.inode):
        raise OSError("segment replaced while reading")
    return key, st.st_size


def same_snapshot(left: SegmentSnapshot, right: SegmentSnapshot) -> bool:
    (lk, ls), (rk, rs) = left, right
    return ls == rs and (lk.dev, lk.inode) == (rk.dev, rk.inode) and same_segment(lk, rk)


def _encode_gap(gap: SinkOverflowGap, size: int = 0, count: int = 1) -> bytes:
    payload: dict[str, object] = {
        "sink": gap.sink.value, "segment_key": segment_dict(gap.segment_key),
        "dropped_events": gap.dropped_events, "detected_ts_epoch": gap.detected_ts_epoch, "reason": gap.reason,
        **({"segment_size": size} if size else {}), **({"count": count} if count > 1 else {}),
    }
    return (json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def _decode_gap(raw: bytes) -> GapRecord | None:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict) or not isinstance(key := segment_from_dict(value.get("segment_key")), SegmentKey):
        return None
    try:
        sink = SinkName(value.get("sink"))
    except (ValueError, TypeError):
        return None
    dropped, size = as_int(value.get("dropped_events"), -1), as_int(value.get("segment_size"), 0)
    detected = as_float(value.get("detected_ts_epoch"), -1.0)
    if dropped < 0 or size < 0 or not math.isfinite(detected) or detected < 0:
        return None
    reason = str(value.get("reason", ""))
    return SinkOverflowGap(sink, key, dropped, detected, reason), size, reason == EVICTION_REASON, max(1, as_int(value.get("count"), 1))


def _listdir(spool_dir: str) -> list[str]:
    try:
        return sorted(os.listdir(spool_dir))
    except OSError:
        return []


def journal_bytes(spool_dir: str) -> int:
    total = 0
    for name in (n for n in _listdir(spool_dir) if n.startswith((GAPS_NAME, QUARANTINE_PREFIX, f".{GAPS_NAME}.", ".spool_ack_"))):
        with suppress(OSError):
            total += os.stat(os.path.join(spool_dir, name)).st_size
    return total


def read_records(spool_dir: str) -> list[GapRecord]:
    records: list[GapRecord] = []
    for name in (n for n in _listdir(spool_dir) if n == GAPS_NAME or n.startswith(f"{GAPS_NAME}.")):
        with suppress(OSError), open(os.path.join(spool_dir, name), "rb") as fh:
            records.extend(rec for raw in fh.read().splitlines() if (rec := _decode_gap(raw)) is not None)
    return records


def _journal_limit(cap: int) -> int:
    return max(2048, min(_JOURNAL_LIMIT, max(0, cap) // 8))


def _compacted_body(records: list[GapRecord], *, fold: bool) -> bytes:
    """Serialize live eviction intents and keep or fold completed rows into per-sink summaries."""
    live = {(g.sink, g.segment_key.segment_uid): (g, sz) for g, sz, pend, _ in records if pend}
    done = [rec for rec in records if not rec[2]]
    chunks = [_encode_gap(g, sz) for g, sz in live.values()]
    if not fold:
        return b"".join(chunks + [_encode_gap(g, sz, cnt) for g, sz, _, cnt in done])
    by_sink: dict[SinkName, tuple[SegmentKey, int, float, int]] = {}
    for g, _, _, cnt in done:
        k, drop, ts, n = by_sink.get(g.sink, (g.segment_key, 0, -1.0, 0))
        by_sink[g.sink] = (g.segment_key if g.detected_ts_epoch >= ts else k, drop + g.dropped_events, max(ts, g.detected_ts_epoch), n + cnt)
    chunks.extend(_encode_gap(SinkOverflowGap(s, k, d, ts, SUMMARY_REASON), count=n) for s, (k, d, ts, n) in by_sink.items())
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


def _repair_journal_tail(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    data = b"".join(iter(lambda: os.read(fd, 65536), b""))
    if not data or data.endswith(b"\n"):
        return data
    cut = data.rfind(b"\n") + 1
    try:
        valid = isinstance(json.loads(data[cut:]), dict)
    except (ValueError, UnicodeDecodeError):
        valid = False
    if valid:
        os.lseek(fd, 0, os.SEEK_END)
        _write_all(fd, b"\n")
    else:
        os.ftruncate(fd, cut)
        os.lseek(fd, cut, os.SEEK_SET)
    os.fsync(fd)
    return (data + b"\n") if valid else data[:cut]


def compact_journal(spool_dir: str, *, cap: int, completed_uids: set[str] | None = None) -> None:
    """Complete finished intents and fold older audit rows into per-sink summaries."""
    path, done_uids = os.path.join(spool_dir, GAPS_NAME), completed_uids or set()
    with _LOCK:
        try:
            with open(path, "rb") as fh:
                raw_bytes = fh.read()
        except FileNotFoundError:
            return
        rows, records, pending_idx = raw_bytes.splitlines(), list[GapRecord](), dict[tuple[SinkName, str], int]()
        changed = bool(raw_bytes) and not raw_bytes.endswith(b"\n")
        for raw in rows:
            if (rec := _decode_gap(raw)) is None:
                changed = True
                continue
            g, sz, pend, cnt = rec
            if pend:
                if g.segment_key.segment_uid in done_uids:
                    rec, changed = (SinkOverflowGap(g.sink, g.segment_key, g.dropped_events, g.detected_ts_epoch, EVICTED_REASON), sz, False, cnt), True
                key = (g.sink, g.segment_key.segment_uid)
                if key in pending_idx:
                    changed, records[pending_idx[key]] = True, rec
                    continue
                pending_idx[key] = len(records)
            records.append(rec)
        if not records and not changed:
            return
        size, limit = len(raw_bytes), _journal_limit(cap)
        fold = size > limit
        body = _compacted_body(records, fold=fold)
        if not fold and len(body) > limit:
            body, fold = _compacted_body(records, fold=True), True
        if changed or fold or len(body) + 256 < size:
            atomic_write_600(path, body)


def append_journal_gap(spool_dir: str, gap: SinkOverflowGap, *, cap: int, segment_size: int = 0, pending: bool = False) -> None:
    """Repair tail, enforce journal limit including live intents, and fsync before publishing."""
    norm = SinkOverflowGap(gap.sink, gap.segment_key, gap.dropped_events, gap.detected_ts_epoch, EVICTION_REASON if pending else gap.reason)
    raw, limit = _encode_gap(norm, segment_size), _journal_limit(cap)
    if len(raw) > limit:
        raise ValueError("overflow gap record exceeds journal limit")
    path = os.path.join(spool_dir, GAPS_NAME)
    with _LOCK:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            data = _repair_journal_tail(fd)
            if len(data) + len(raw) <= limit:
                os.lseek(fd, 0, os.SEEK_END)
                _write_all(fd, raw)
                os.fsync(fd)
            else:
                records = [r for line in data.splitlines() if (r := _decode_gap(line)) is not None]
                body = _compacted_body(records + [(norm, segment_size, pending, 1)], fold=True)
                os.close(fd)
                fd = -1
                if len(body) > limit:
                    if len(data) > limit and len(existing := _compacted_body(records, fold=True)) <= limit:
                        atomic_write_600(path, existing)
                    raise OSError("overflow gap journal limit exceeded")
                atomic_write_600(path, body)
                return
        finally:
            if fd >= 0:
                os.close(fd)
        _fsync_dir(spool_dir)


def _verify_snap(spool_dir: str, name: str, expected: SegmentSnapshot, msg: str) -> None:
    if not same_snapshot(segment_snapshot(spool_dir, name), expected):
        raise OSError(msg)


def quarantine_segment(spool_dir: str, name: str, expected: SegmentSnapshot) -> str:
    """Atomically isolate a verified inode; restore (never unlink) a raced replacement."""
    with _LOCK:
        _verify_snap(spool_dir, name, expected, "segment identity changed before eviction")
        path = os.path.join(spool_dir, name)
        target = os.path.join(spool_dir, f"{QUARANTINE_PREFIX}{os.getpid()}-{uuid.uuid4().hex}")
        os.rename(path, target)
        _fsync_dir(spool_dir)
        try:
            _verify_snap(spool_dir, os.path.basename(target), expected, "segment identity changed during eviction")
        except OSError:
            with suppress(FileExistsError):
                os.link(target, path)
                os.unlink(target)
                _fsync_dir(spool_dir)
            raise
        return target


def quarantine_entries(spool_dir: str) -> list[tuple[str, SegmentSnapshot]]:
    entries: list[tuple[str, SegmentSnapshot]] = []
    for name in (n for n in _listdir(spool_dir) if n.startswith(QUARANTINE_PREFIX)):
        with suppress(OSError):
            entries.append((name, segment_snapshot(spool_dir, name)))
    return entries


def unlink_verified(spool_dir: str, name: str, expected: SegmentSnapshot) -> None:
    _verify_snap(spool_dir, name, expected, "segment identity changed before unlink")
    os.unlink(os.path.join(spool_dir, name))
    _fsync_dir(spool_dir)
