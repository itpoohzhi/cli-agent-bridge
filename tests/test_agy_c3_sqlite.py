"""Regression coverage for directory FD ownership and per-tick BLOB limits."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import copyfile

import pytest

from adapters import agy_sqlite_ro as ro
from core.agy_reasoning_proto import ProtoExtractStatus
from tests.test_agy_sqlite_ro import Bench

KIB = 1024
# Bench.put wraps the text in two tags and two three-byte lengths.
HEADER_BYTES = 2 + 1 + 2 * 3


def _fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_deep_wal_reader_fd_peak(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    directory = root.joinpath(*("level",) * 8, "conversations")
    directory.mkdir(parents=True, mode=0o700)
    db = directory / "cid.db"
    # A separate inode avoids SQLite parking a reader FD for a same-process writer.
    seed = Bench(root)
    with closing(seed.writer):
        seed.put(0, "from WAL")
        _ = copyfile(seed.db, db)
        wal = copyfile(root / "cid.db-wal", directory / "cid.db-wal")
        assert wal.stat().st_size > 0

    samples: list[int] = []

    def observe(cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        if cursor.connection.in_transaction:
            samples.append(_fds() - before)
        return row

    def register(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            conn.row_factory = observe

    before = _fds()
    snap = ro.read_sqlite_snapshot(db, hooks=ro.SqliteReadHooks(register_conn=register))
    assert _fds() == before
    assert snap.status is ro.SqliteReadStatus.OK
    assert [row.text for row in snap.rows] == ["from WAL"]
    assert samples and 0 < max(samples) <= 6


@pytest.mark.parametrize("symlink", [False, True])
def test_failed_parent_walk_releases_fds(tmp_path: Path, symlink: bool) -> None:
    root = tmp_path.resolve()
    middle = root / "nested" / "middle"
    middle.parent.mkdir(mode=0o700)
    expected = ro.SqliteReadStatus.MISSING
    if symlink:
        middle.symlink_to(root, target_is_directory=True)
        expected = ro.SqliteReadStatus.UNSAFE_PATH
    before = _fds()
    result = ro.read_sqlite_snapshot(middle / "conversations" / "cid.db")
    assert _fds() == before
    assert result.status is expected


@pytest.mark.parametrize("batch_kib", [256, 512])
def test_large_blob_limit_cannot_expand_tick(tmp_path: Path, batch_kib: int) -> None:
    bench = Bench(tmp_path.resolve())
    config = ro.SqliteReadConfig(
        max_batch_bytes=batch_kib * KIB, max_blob_bytes=512 * KIB
    )
    texts = [char * (200 * KIB - HEADER_BYTES) for char in "ab"]
    with closing(bench.writer):
        for idx, text in enumerate(texts):
            bench.put(idx, text)
        first = ro.read_sqlite_snapshot(bench.db, config=config)
        second = ro.read_sqlite_snapshot(bench.db, config=config, watermark=1)
        end = ro.read_sqlite_snapshot(bench.db, config=config, watermark=2)
    assert first.status is second.status is end.status is ro.SqliteReadStatus.OK
    assert [row.idx for row in first.rows] == [0]
    assert first.reason == "budget_deferred"
    assert [row.idx for row in second.rows] == [1]
    assert not second.reason and not end.rows
    for row in (*first.rows, *second.rows):
        assert row.raw_byte_len == 200 * KIB and row.text == texts[row.idx]


def test_blob_larger_than_tick_does_not_block_tail(tmp_path: Path) -> None:
    fetched: list[int] = []

    def observe(_cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        fetched.extend(len(value) for value in row if isinstance(value, bytes))
        return row

    def register(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            conn.row_factory = observe

    bench = Bench(tmp_path.resolve())
    config = ro.SqliteReadConfig(max_batch_bytes=128 * KIB, max_blob_bytes=512 * KIB)
    hooks = ro.SqliteReadHooks(register_conn=register)
    with closing(bench.writer):
        bench.put(0, "x" * (config.max_batch_bytes + 1 - HEADER_BYTES))
        bench.put(1, "tail")
        snap = ro.read_sqlite_snapshot(bench.db, config=config, hooks=hooks)
    assert snap.status is ro.SqliteReadStatus.OK and not snap.reason
    big, tail = snap.rows
    assert big.blob_oversized and big.extract_status is ProtoExtractStatus.OVERSIZED
    assert big.raw_byte_len == config.max_batch_bytes + 1 and not big.text
    assert (tail.idx, tail.text) == (1, "tail")
    assert fetched == [HEADER_BYTES + len("tail")]
