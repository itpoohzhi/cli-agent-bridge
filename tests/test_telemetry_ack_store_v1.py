"""W05: компактные per-sink ACK, защита от подмены сегмента и безопасный GC (CLM-02/03/04)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from core.telemetry_ack_store import (
    MAX_ACK_BYTES,
    MAX_ACK_TOTAL_BYTES,
    append_overflow_gap,
    ack_path,
    load_ack_cursor,
    min_acked_offset,
    prune_db_acked_segments,
    resume_offset,
    save_ack_cursor,
)
from core.telemetry_contracts import SegmentKey, SinkAckCursor, SinkName, SinkOverflowGap, SinkState
from core.telemetry_spool_common import build_segment_key


def _segment(spool_dir: Path, gen: int, raw: bytes) -> Path:
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = spool_dir / f"spool-gc-{os.getpid()}-{gen:06d}.ndjson"
    path.write_bytes(raw)
    path.chmod(0o600)
    return path


def _cursor(sink: SinkName, key: SegmentKey, offset: int) -> SinkAckCursor:
    return SinkAckCursor(sink, key, offset, f"evt-{sink.value}", SinkState.ACTIVE)


def test_build_segment_key_hashes_only_first_4096_bytes(tmp_path: Path) -> None:
    """CLM-04: ключ содержит identity файла и sha256 первого ограниченного префикса."""
    raw = b"x" * 5000 + b"\n" + b"second-line\n"
    path = _segment(tmp_path, 0, raw)
    key = build_segment_key(str(tmp_path), path.name)
    st = path.stat()
    created_ns = getattr(st, "st_birthtime_ns", st.st_ctime_ns)
    assert key.first_line_sha256 == hashlib.sha256(b"x" * 4096).hexdigest()
    assert key.segment_uid == f"{st.st_dev}:{st.st_ino}:{created_ns}"
    assert (key.created_ns, key.inode, key.rel_path, key.dev) == (
        created_ns,
        st.st_ino,
        path.name,
        st.st_dev,
    )


def test_three_ack_files_are_compact_private_and_round_trip(tmp_path: Path) -> None:
    """CLM-02: три независимых ACK <=1024 B, сумма <=3072 B, режим 0600, без списков хешей."""
    path = _segment(tmp_path, 0, b'{"request_id":"ack"}\n')
    key = build_segment_key(str(tmp_path), path.name)
    paths: list[Path] = []
    for sink in SinkName:
        cursor = _cursor(sink, key, 128)
        save_ack_cursor(str(tmp_path), cursor)
        ack_file = Path(ack_path(str(tmp_path), sink))
        raw = ack_file.read_bytes()
        assert len(raw) <= MAX_ACK_BYTES == 1024
        assert ack_file.stat().st_mode & 0o777 == 0o600
        assert load_ack_cursor(str(tmp_path), sink, key) == cursor
        payload = json.loads(raw)
        assert isinstance(payload, dict)
        assert payload["offset"] == 128 and "hashes" not in payload
        paths.append(ack_file)
    assert [p.name for p in paths] == [
        "spool_ack_usage_jsonl.json",
        "spool_ack_db.json",
        "spool_ack_cli_usage_jsonl.json",
    ]
    assert sum(p.stat().st_size for p in paths) <= MAX_ACK_TOTAL_BYTES == 3072


def test_resume_resets_offset_when_inode_is_reused(tmp_path: Path) -> None:
    """CLM-04: тот же inode с другим first_line_sha256 не продолжает старый offset."""
    path = _segment(tmp_path, 0, b'{"request_id":"before"}\n')
    before = build_segment_key(str(tmp_path), path.name)
    save_ack_cursor(str(tmp_path), _cursor(SinkName.DB, before, path.stat().st_size))
    assert resume_offset(str(tmp_path), SinkName.DB, before) == path.stat().st_size
    with path.open("r+b") as fh:
        fh.write(b'{"request_id":"after!"}\n')
        fh.truncate()
    after = build_segment_key(str(tmp_path), path.name)
    assert after.inode == before.inode
    assert after.first_line_sha256 != before.first_line_sha256
    assert resume_offset(str(tmp_path), SinkName.DB, after) == 0
    same_uid = replace(after, segment_uid=before.segment_uid)
    assert resume_offset(str(tmp_path), SinkName.DB, same_uid) == 0


def test_oversized_ack_is_rejected_before_replace(tmp_path: Path) -> None:
    """CLM-02: нельзя атомарно опубликовать ACK крупнее жёсткого лимита 1024 B."""
    path = _segment(tmp_path, 0, b"{}\n")
    key = build_segment_key(str(tmp_path), path.name)
    cursor = replace(_cursor(SinkName.DB, key, 1), last_event_key="x" * 2000)
    with pytest.raises(ValueError, match="1024"):
        save_ack_cursor(str(tmp_path), cursor)
    assert not Path(ack_path(str(tmp_path), SinkName.DB)).exists()


def test_append_overflow_gap_is_private_jsonl(tmp_path: Path) -> None:
    """CLM-02: вытеснение вторичного синка журналируется одной JSONL-строкой с режимом 0600."""
    path = _segment(tmp_path, 0, b'{"request_id":"dropped"}\n')
    key = build_segment_key(str(tmp_path), path.name)
    gap = SinkOverflowGap(SinkName.USAGE_JSONL, key, 7, 123.5, "queue_full")
    append_overflow_gap(str(tmp_path), gap)
    journal = tmp_path / "sink_overflow_gaps.jsonl"
    rows = journal.read_text(encoding="utf-8").splitlines()
    assert journal.stat().st_mode & 0o777 == 0o600 and len(rows) == 1
    payload = json.loads(rows[0])
    assert payload["sink"] == "usage_jsonl" and payload["dropped_events"] == 7
    assert payload["segment_key"]["segment_uid"] == key.segment_uid


def test_gc_cap_does_not_block_db_and_logs_lagging_usage(tmp_path: Path) -> None:
    """CLM-03: cap=max_files*max_file_bytes; DB подтверждён, отставший usage вытесняется в gap."""
    raw = b'{"request_id":"gp"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(3)]
    keys = [build_segment_key(str(tmp_path), p.name) for p in paths]
    for sink, key, offset in (
        (SinkName.DB, keys[-1], len(raw)),
        (SinkName.USAGE_JSONL, keys[0], 0),
        (SinkName.CLI_USAGE_JSONL, keys[-1], len(raw)),
    ):
        save_ack_cursor(str(tmp_path), _cursor(sink, key, offset))
    total = sum(p.stat().st_size for p in paths)
    assert min_acked_offset(str(tmp_path), max_files=2, max_file_bytes=80) == 160
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=80) == 1
    assert sum(p.stat().st_size for p in paths if p.exists()) <= 160 < total
    assert not paths[0].exists() and all(p.exists() for p in paths[1:])
    gaps = (tmp_path / "sink_overflow_gaps.jsonl").read_text(encoding="utf-8").splitlines()
    gap = json.loads(gaps[0])
    assert len(gaps) == 1 and gap["sink"] == "usage_jsonl" and gap["dropped_events"] == 4
    assert gap["segment_key"]["segment_uid"] == keys[0].segment_uid
    assert resume_offset(str(tmp_path), SinkName.DB, keys[-1]) == len(raw)
    assert resume_offset(str(tmp_path), SinkName.USAGE_JSONL, keys[0]) == len(raw)
    assert sum(Path(ack_path(str(tmp_path), s)).stat().st_size for s in SinkName) <= MAX_ACK_TOTAL_BYTES


def test_gc_never_deletes_segment_without_canonical_db_ack(tmp_path: Path) -> None:
    """CLM-03: полный ACK вторичного синка не заменяет обязательное подтверждение db."""
    raw = b'{"request_id":"keep"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    key = build_segment_key(str(tmp_path), paths[-1].name)
    save_ack_cursor(
        str(tmp_path), _cursor(SinkName.USAGE_JSONL, key, paths[-1].stat().st_size)
    )
    assert min_acked_offset(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert all(p.exists() for p in paths)
    assert not (tmp_path / "sink_overflow_gaps.jsonl").exists()


def test_gc_respects_partial_db_ack_and_under_cap_lag(tmp_path: Path) -> None:
    """CLM-03: ниже cap учитывается лаг вторичных синков; частично подтверждённый db-сегмент не удаляется."""
    raw = b'{"request_id":"gp"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    keys = [build_segment_key(str(tmp_path), p.name) for p in paths]
    save_ack_cursor(str(tmp_path), _cursor(SinkName.DB, keys[0], len(raw) // 2))
    save_ack_cursor(str(tmp_path), _cursor(SinkName.USAGE_JSONL, keys[0], 20))
    assert min_acked_offset(str(tmp_path), max_files=4, max_file_bytes=80) == 20
    assert min_acked_offset(str(tmp_path), max_files=1, max_file_bytes=80) == len(raw) // 2
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert all(p.exists() for p in paths)
