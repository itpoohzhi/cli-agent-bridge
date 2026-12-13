"""W05: компактные per-sink ACK, защита от подмены сегмента и безопасный GC (CLM-02/03/04)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import telemetry_ack_store as store, telemetry_gap_journal as journal
from core.telemetry_ack_store import (
    MAX_ACK_BYTES, MAX_ACK_TOTAL_BYTES, ack_path, append_overflow_gap, load_ack_cursor,
    min_acked_offset, prune_db_acked_segments, resume_offset, save_ack_cursor,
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


def _created_ns(st: os.stat_result | SimpleNamespace) -> int:
    birth_ns = getattr(st, "st_birthtime_ns", None)
    if isinstance(birth_ns, int) and birth_ns > 0:
        return birth_ns
    birth_s = getattr(st, "st_birthtime", None)
    return int(round(birth_s * 1_000_000_000)) if isinstance(birth_s, (int, float)) and birth_s > 0 else 0


def test_build_segment_key_hashes_only_first_4096_bytes(tmp_path: Path) -> None:
    """CLM-04/RW-023: bounded digest and immutable dev:inode:birthtime:digest identity."""
    path = _segment(tmp_path, 0, b"x" * 5000 + b"\n" + b"second-line\n")
    key, st = build_segment_key(str(tmp_path), path.name), path.stat()
    created_ns, first_sha = _created_ns(st), hashlib.sha256(b"x" * 4096).hexdigest()
    assert key.first_line_sha256 == first_sha and key.segment_uid == f"{st.st_dev}:{st.st_ino}:{created_ns}:{first_sha[:16]}"
    assert (key.created_ns, key.inode, key.rel_path, key.dev) == (created_ns, st.st_ino, path.name, st.st_dev)
    with path.open("ab") as fh:
        fh.write(b"appended\n")
    assert created_ns != path.stat().st_ctime_ns and build_segment_key(str(tmp_path), path.name) == key


@pytest.mark.parametrize("birthtime", [None, 1_234_567_890.25])
def test_build_segment_key_birthtime_fallback_never_uses_ctime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, birthtime: float | None) -> None:
    path = _segment(tmp_path, 0, b"x" * 5000 + b"\n")
    st = SimpleNamespace(st_mode=0o100600, st_dev=10, st_ino=20, st_ctime_ns=999_000_000_000, st_birthtime_ns=None if birthtime is not None else 0, st_birthtime=birthtime)
    monkeypatch.setattr("core.telemetry_spool_common.open_regular_ro", lambda _p: (os.open(path, os.O_RDONLY), st))
    monkeypatch.setattr("core.telemetry_spool_common.os.lstat", lambda _p: st)
    key = build_segment_key(str(tmp_path), path.name)
    expected, digest = 0 if birthtime is None else int(round(birthtime * 1_000_000_000)), hashlib.sha256(path.read_bytes()[:4096]).hexdigest()
    assert (key.created_ns, key.segment_uid) == (expected, f"10:20:{expected}:{digest[:16]}")


def test_three_ack_files_are_compact_private_and_round_trip(tmp_path: Path) -> None:
    """CLM-02: три независимых ACK <=1024 B, сумма <=3072 B, режим 0600, без списков хешей."""
    key = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b'{"request_id":"ack"}\n').name)
    paths: list[Path] = []
    for sink in SinkName:
        cursor = _cursor(sink, key, 128)
        save_ack_cursor(str(tmp_path), cursor)
        ack_file = Path(ack_path(str(tmp_path), sink))
        raw = ack_file.read_bytes()
        payload = json.loads(raw)
        assert len(raw) <= MAX_ACK_BYTES == 1024 and ack_file.stat().st_mode & 0o777 == 0o600
        assert load_ack_cursor(str(tmp_path), sink, key) == cursor and isinstance(payload, dict) and payload["offset"] == 128 and "hashes" not in payload
        paths.append(ack_file)
    assert [p.name for p in paths] == ["spool_ack_usage_jsonl.json", "spool_ack_db.json", "spool_ack_cli_usage_jsonl.json"]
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
    assert after.inode == before.inode and after.first_line_sha256 != before.first_line_sha256
    assert resume_offset(str(tmp_path), SinkName.DB, after) == 0
    assert resume_offset(str(tmp_path), SinkName.DB, replace(after, segment_uid=before.segment_uid)) == 0


def test_oversized_ack_is_rejected_before_replace(tmp_path: Path) -> None:
    """CLM-02: нельзя атомарно опубликовать ACK крупнее жёсткого лимита 1024 B."""
    key = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b"{}\n").name)
    with pytest.raises(ValueError, match="1024"):
        save_ack_cursor(str(tmp_path), replace(_cursor(SinkName.DB, key, 1), last_event_key="x" * 2000))
    assert not Path(ack_path(str(tmp_path), SinkName.DB)).exists()


def test_append_overflow_gap_is_private_jsonl(tmp_path: Path) -> None:
    """CLM-02: вытеснение вторичного синка журналируется одной JSONL-строкой с режимом 0600."""
    key = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b'{"request_id":"dropped"}\n').name)
    append_overflow_gap(str(tmp_path), SinkOverflowGap(SinkName.USAGE_JSONL, key, 7, 123.5, "queue_full"))
    gaps_file = tmp_path / "sink_overflow_gaps.jsonl"
    rows = gaps_file.read_text(encoding="utf-8").splitlines()
    payload = json.loads(rows[0])
    assert gaps_file.stat().st_mode & 0o777 == 0o600 and len(rows) == 1
    assert payload["sink"] == "usage_jsonl" and payload["dropped_events"] == 7 and payload["segment_key"]["segment_uid"] == key.segment_uid


def test_gc_cap_does_not_block_db_and_logs_lagging_usage(tmp_path: Path) -> None:
    """CLM-03: cap=max_files*max_file_bytes; DB подтверждён, отставший usage вытесняется в gap."""
    paths, keys, raw = _setup_eviction(tmp_path)
    total = sum(p.stat().st_size for p in paths)
    assert min_acked_offset(str(tmp_path), max_files=2, max_file_bytes=80) == 160
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=80) == 1
    assert sum(p.stat().st_size for p in paths if p.exists()) <= 160 < total
    assert not paths[0].exists() and all(p.exists() for p in paths[1:])
    gaps = (tmp_path / "sink_overflow_gaps.jsonl").read_text(encoding="utf-8").splitlines()
    gap = json.loads(gaps[0])
    assert len(gaps) == 1 and gap["sink"] == "usage_jsonl" and gap["dropped_events"] == 4 and gap["segment_key"]["segment_uid"] == keys[0].segment_uid
    assert resume_offset(str(tmp_path), SinkName.DB, keys[-1]) == len(raw) and resume_offset(str(tmp_path), SinkName.USAGE_JSONL, keys[0]) == len(raw)
    assert sum(Path(ack_path(str(tmp_path), s)).stat().st_size for s in SinkName) <= MAX_ACK_TOTAL_BYTES


def test_gc_never_deletes_segment_without_canonical_db_ack(tmp_path: Path) -> None:
    """CLM-03: полный ACK вторичного синка не заменяет обязательное подтверждение db."""
    raw = b'{"request_id":"keep"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    save_ack_cursor(str(tmp_path), _cursor(SinkName.USAGE_JSONL, build_segment_key(str(tmp_path), paths[-1].name), paths[-1].stat().st_size))
    assert min_acked_offset(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert all(p.exists() for p in paths) and not (tmp_path / "sink_overflow_gaps.jsonl").exists()


def test_gc_respects_partial_db_ack_and_under_cap_lag(tmp_path: Path) -> None:
    """CLM-03: ниже cap учитывается лаг вторичных синков; частично подтверждённый db-сегмент не удаляется."""
    raw = b'{"request_id":"gp"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    key = build_segment_key(str(tmp_path), paths[0].name)
    save_ack_cursor(str(tmp_path), _cursor(SinkName.DB, key, len(raw) // 2))
    save_ack_cursor(str(tmp_path), _cursor(SinkName.USAGE_JSONL, key, 20))
    assert min_acked_offset(str(tmp_path), max_files=4, max_file_bytes=80) == 20
    assert min_acked_offset(str(tmp_path), max_files=1, max_file_bytes=80) == len(raw) // 2
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0 and all(p.exists() for p in paths)


def _setup_eviction(tmp_path: Path) -> tuple[list[Path], list[SegmentKey], bytes]:
    raw = b'{"request_id":"rw"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(3)]
    keys = [build_segment_key(str(tmp_path), p.name) for p in paths]
    for sink, key, off in ((SinkName.DB, keys[-1], len(raw)), (SinkName.USAGE_JSONL, keys[0], 0), (SinkName.CLI_USAGE_JSONL, keys[-1], len(raw))):
        save_ack_cursor(str(tmp_path), _cursor(sink, key, off))
    return paths, keys, raw


def test_rw021_fail_gap_write_keeps_segment_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-021: failed gap journal append must never unlink or quarantine the segment."""
    paths, _, _ = _setup_eviction(tmp_path)
    monkeypatch.setattr(journal, "append_journal_gap", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=80) == 0 and all(p.exists() for p in paths)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(journal.QUARANTINE_PREFIX)]


def test_rw023_replaced_segment_on_same_path_is_not_unlinked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-023: segment atomically replaced on the same path during eviction is never unlinked."""
    paths, keys, raw = _setup_eviction(tmp_path)
    save_ack_cursor(str(tmp_path), _cursor(SinkName.DB, keys[0], len(raw)))
    replacement, orig_append = b'{"request_id":"brand_new"}\n', journal.append_journal_gap

    def _swap(sdir: str, gap: SinkOverflowGap, *, cap: int, segment_size: int = 0, pending: bool = False) -> None:
        (fresh := tmp_path / ".fresh.tmp").write_bytes(replacement)
        os.replace(fresh, paths[0])
        orig_append(sdir, gap, cap=cap, segment_size=segment_size, pending=pending)

    monkeypatch.setattr(journal, "append_journal_gap", _swap)
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=80) == 0
    assert paths[0].exists() and paths[0].read_bytes() == replacement


def test_rw024_unread_events_error_blocks_silent_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-024: UnreadEventsError on unreadable segment prevents silent eviction."""
    with pytest.raises(store.UnreadEventsError):
        store._count_unread_events(str(tmp_path / "missing.ndjson"), 0)
    paths, _, _ = _setup_eviction(tmp_path)
    monkeypatch.setattr(store, "_count_unread_events", lambda *_a, **_k: (_ for _ in ()).throw(store.UnreadEventsError("unreadable")))
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=80) == 0
    assert paths[0].exists() and not (tmp_path / store.GAPS_NAME).exists()


def test_rw025_gap_journal_counted_in_cap_and_compacted(tmp_path: Path) -> None:
    """RW-025: sink_overflow_gaps.jsonl counts toward cap and compacts preserving intents + dropped sums."""
    raw = b'{"request_id":"cap"}\n' * 4
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    keys = [build_segment_key(str(tmp_path), p.name) for p in paths]
    for sink in SinkName:
        save_ack_cursor(str(tmp_path), _cursor(sink, keys[-1], len(raw)))
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=100) == 0
    for idx in range(7):
        append_overflow_gap(str(tmp_path), SinkOverflowGap(SinkName.USAGE_JSONL, keys[0], 3, 100.0 + idx, "overflow"))
    journal.append_journal_gap(str(tmp_path), SinkOverflowGap(SinkName.CLI_USAGE_JSONL, keys[1], 2, 200.0, "p"), cap=1000, pending=True)
    journal.compact_journal(str(tmp_path), cap=200)
    recs = journal.read_records(str(tmp_path))
    assert len(recs) == 2 and (tmp_path / store.GAPS_NAME).stat().st_size <= 2048
    assert any(r[2] and r[0].sink is SinkName.CLI_USAGE_JSONL for r in recs) and sum(r[0].dropped_events for r in recs if r[0].sink is SinkName.USAGE_JSONL) == 21
    assert prune_db_acked_segments(str(tmp_path), max_files=2, max_file_bytes=100) >= 1 and not paths[0].exists()


def test_rw026_fsync_dir_called_after_os_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-026: atomic ACK and journal writes invoke _fsync_dir strictly after os.replace."""
    key = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b'{"request_id":"fsync"}\n').name)
    calls, orig_replace, orig_fsync = list[str](), os.replace, journal._fsync_dir
    monkeypatch.setattr(journal.os, "replace", lambda s, d: (calls.append("replace"), orig_replace(s, d))[1])
    monkeypatch.setattr(journal, "_fsync_dir", lambda d: (calls.append("fsync_dir"), orig_fsync(d))[1])
    save_ack_cursor(str(tmp_path), _cursor(SinkName.DB, key, 10))
    assert calls == ["replace", "fsync_dir"]


def test_rw012_prune_halts_on_first_unevictable_older_segment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """RW-012: prune halts (breaks) on first un-evictable older segment instead of deleting newer ones."""
    paths, _, _ = _setup_eviction(tmp_path)
    orig_same, orig_quarantine = journal.same_snapshot, journal.quarantine_segment
    monkeypatch.setattr(journal, "same_snapshot", lambda a, b: False if a[0].rel_path == paths[0].name else orig_same(a, b))
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0 and all(p.exists() for p in paths)
    monkeypatch.undo()
    monkeypatch.setattr(journal, "quarantine_segment", lambda s, n, e: (_ for _ in ()).throw(OSError("locked")) if n == paths[0].name else orig_quarantine(s, n, e))
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0 and all(p.exists() for p in paths)


def test_rw013_recover_pending_cleans_caught_up_quarantine_without_spurious_gap(tmp_path: Path) -> None:
    """RW-013: orphaned quarantine with all secondary sinks caught up is unlinked with zero spurious gaps."""
    raw = b'{"request_id":"q"}\n' * 3
    paths = [_segment(tmp_path, gen, raw) for gen in range(2)]
    keys = [build_segment_key(str(tmp_path), p.name) for p in paths]
    for sink, key in ((SinkName.DB, keys[1]), (SinkName.CLI_USAGE_JSONL, keys[1]), (SinkName.USAGE_JSONL, keys[0])):
        save_ack_cursor(str(tmp_path), _cursor(sink, key, len(raw)))
    qpath = Path(journal.quarantine_segment(str(tmp_path), paths[0].name, (keys[0], len(raw))))
    assert qpath.exists() and store._recover_pending(str(tmp_path), cap=160) is True
    assert not qpath.exists() and not (tmp_path / store.GAPS_NAME).exists()
    assert load_ack_cursor(str(tmp_path), SinkName.USAGE_JSONL, keys[0]) == _cursor(SinkName.USAGE_JSONL, keys[0], len(raw))
    assert load_ack_cursor(str(tmp_path), SinkName.CLI_USAGE_JSONL, keys[1]) == _cursor(SinkName.CLI_USAGE_JSONL, keys[1], len(raw))


def test_rw014_journal_tail_recovery_newline_and_torn_json(tmp_path: Path) -> None:
    """RW-014: valid JSON tail without newline gets \n; torn partial JSON tail is truncated before O_APPEND."""
    key = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b'{"request_id":"t"}\n').name)
    gaps_file = tmp_path / store.GAPS_NAME
    g1, g2, g3 = (SinkOverflowGap(s, key, d, float(d * 10), "overflow") for s, d in ((SinkName.USAGE_JSONL, 1), (SinkName.USAGE_JSONL, 2), (SinkName.CLI_USAGE_JSONL, 3)))
    gaps_file.write_bytes(journal._encode_gap(g1).rstrip(b"\n"))
    journal.append_journal_gap(str(tmp_path), g2, cap=16384)
    assert len(journal.read_records(str(tmp_path))) == 2 and gaps_file.read_bytes().endswith(b"\n")
    with gaps_file.open("ab") as fh:
        fh.write(b'{"sink":"usage_jsonl","broken')
    journal.append_journal_gap(str(tmp_path), g3, cap=16384)
    raw_after = gaps_file.read_bytes()
    assert b"broken" not in raw_after and raw_after.endswith(b"\n") and [r[0].dropped_events for r in journal.read_records(str(tmp_path))] == [1, 2, 3]


def test_rw015_journal_limit_enforced_with_live_intents_no_drop(tmp_path: Path) -> None:
    """RW-015: journal stays <= _journal_limit(cap), raises OSError rather than dropping live intents."""
    base = build_segment_key(str(tmp_path), _segment(tmp_path, 0, b'{"request_id":"lim"}\n').name)
    cap, limit, inserted = 8192, journal._journal_limit(8192), 0
    with pytest.raises(OSError, match="limit"):
        for idx in range(30):
            journal.append_journal_gap(str(tmp_path), SinkOverflowGap(SinkName.USAGE_JSONL, replace(base, segment_uid=f"uid-{idx:03d}"), 1, float(idx), "p"), cap=cap, pending=True)
            inserted += 1
    recs = journal.read_records(str(tmp_path))
    assert inserted >= 1 and (tmp_path / store.GAPS_NAME).stat().st_size <= limit and len(recs) == inserted and all(r[2] for r in recs)
    (fold_dir := tmp_path / "fold").mkdir()
    for idx in range(10):
        journal.append_journal_gap(str(fold_dir), SinkOverflowGap(SinkName.USAGE_JSONL, base, 5, float(idx), "done"), cap=cap)
    journal.append_journal_gap(str(fold_dir), SinkOverflowGap(SinkName.CLI_USAGE_JSONL, base, 2, 99.0, "p"), cap=cap, pending=True)
    folded = journal.read_records(str(fold_dir))
    assert (fold_dir / store.GAPS_NAME).stat().st_size <= limit and any(r[2] and r[0].sink is SinkName.CLI_USAGE_JSONL for r in folded)
    assert sum(r[0].dropped_events for r in folded if r[0].sink is SinkName.USAGE_JSONL) == 50


def test_c4_quarantine_oserror_blocks_pruning_newer_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """F-003: localized OSError in quarantine recovery aborts prune before evicting newer active segments."""
    paths, keys, raw = _setup_eviction(tmp_path)
    qpath = Path(journal.quarantine_segment(str(tmp_path), paths[0].name, (keys[0], len(raw))))
    orig_count = store._count_unread_events
    monkeypatch.setattr(
        store, "_count_unread_events",
        lambda p, off: (_ for _ in ()).throw(OSError("q-locked")) if p == str(qpath) else orig_count(p, off),
    )
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) == 0
    assert qpath.exists() and paths[1].exists() and paths[2].exists()
    monkeypatch.undo()
    assert prune_db_acked_segments(str(tmp_path), max_files=1, max_file_bytes=80) >= 1
    assert not qpath.exists() and not paths[1].exists()
