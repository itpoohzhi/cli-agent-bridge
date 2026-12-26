from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from adapters import agy_sqlite_ro as ro

CONNECT = sqlite3.connect
TABLE = "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB)"


@pytest.fixture
def wal(tmp_path: Path) -> Iterator[tuple[Path, sqlite3.Connection]]:
    directory = tmp_path.resolve() / "conversations"
    directory.mkdir()
    path = directory / "cid.db"
    writer = CONNECT(path, isolation_level=None)
    try:
        _ = writer.execute("PRAGMA journal_mode=WAL")
        _ = writer.execute(TABLE)
        _ = writer.execute("INSERT INTO steps VALUES (0,15,3,x'')")
        yield path, writer
    finally:
        writer.close()


def _stage_replacement(db: Path, suffix: str) -> tuple[Path, Path, Path]:
    target = db.parent if suffix == "parent" else db.with_name(db.name + suffix)
    if suffix == "-journal":
        target.touch()
    replacement = target.with_name(target.name + ".alternate")
    if target.is_dir():
        replacement.mkdir()
        for file in target.iterdir():
            _ = (replacement / file.name).write_bytes(file.read_bytes())
    else:
        _ = replacement.write_bytes(target.read_bytes())
    return target, replacement, target.with_name(target.name + ".original")


@pytest.mark.parametrize("suffix", ("", "-wal", "-shm", "-journal", "parent"))
def test_replacement_at_connect_discards_snapshot_and_anchor(
    wal: tuple[Path, sqlite3.Connection], monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    db, _ = wal
    target, replacement, moved = _stage_replacement(db, suffix)

    def connect(
        database: str, *, uri: bool, check_same_thread: bool, timeout: float
    ) -> sqlite3.Connection:
        _ = target.rename(moved)
        _ = replacement.rename(target)
        return CONNECT(
            database, uri=uri, check_same_thread=check_same_thread, timeout=timeout
        )

    monkeypatch.setattr(sqlite3, "connect", connect)
    for read in (ro.read_sqlite_snapshot, ro.read_sqlite_max_idx):
        try:
            result = read(db, conv_dir=db.parent)
            assert result.status is ro.SqliteReadStatus.UNSAFE_PATH
            assert (
                result.rows if isinstance(result, ro.SqliteSnapshot) else result.max_idx
            ) in ((), None)
        finally:
            _ = target.rename(replacement)
            _ = moved.rename(target)


def test_replacement_during_read_discards_snapshot(
    wal: tuple[Path, sqlite3.Connection],
) -> None:
    db, _ = wal
    journal = db.with_name(db.name + "-journal")
    journal.touch()
    seen: list[sqlite3.Connection | None] = []

    def register(conn: sqlite3.Connection | None) -> None:
        seen.append(conn)
        if conn is not None:
            conn.set_trace_callback(swap)

    def swap(sql: str) -> None:
        if sql.lstrip().startswith("SELECT") and journal.exists():
            _ = journal.rename(journal.with_suffix(".old"))
            journal.touch()

    hooks = ro.SqliteReadHooks(register_conn=register)
    result = ro.read_sqlite_snapshot(db, hooks=hooks)
    assert (result.status, result.rows) == (ro.SqliteReadStatus.UNSAFE_PATH, ())
    _assert_closed(seen)


def _assert_closed(seen: list[sqlite3.Connection | None]) -> None:
    conn, cleared = seen
    assert conn is not None and cleared is None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = conn.execute("SELECT 1")


def test_writable_conversation_directory_is_refused(
    wal: tuple[Path, sqlite3.Connection],
) -> None:
    db, _ = wal
    original = db.parent.stat().st_mode
    db.parent.chmod(0o777)
    try:
        assert ro.read_sqlite_max_idx(db).status is ro.SqliteReadStatus.UNSAFE_PATH
    finally:
        db.parent.chmod(original)


@pytest.mark.parametrize(("size", "first_count"), [(262_144, 1), (96_000, 2), (64, 16)])
def test_blob_materialization_stops_at_ordered_prefix(
    wal: tuple[Path, sqlite3.Connection],
    size: int,
    first_count: int,
) -> None:
    db, writer = wal
    _ = writer.execute("DELETE FROM steps")
    _ = writer.executemany(
        "INSERT INTO steps VALUES (?,15,3,?)", ((i, b"a" * size) for i in range(20))
    )
    sizes: list[int] = []

    def row_factory(
        _cursor: sqlite3.Cursor, row: tuple[object, ...]
    ) -> tuple[object, ...]:
        sizes.extend(len(value) for value in row if isinstance(value, bytes))
        return row

    def register(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            conn.row_factory = row_factory

    watermark, read = 0, list[int]()
    while watermark < 20:
        sizes.clear()
        hooks = ro.SqliteReadHooks(register_conn=register)
        snap = ro.read_sqlite_snapshot(db, watermark=watermark, hooks=hooks)
        take = min(first_count, 20 - watermark)
        assert snap.status is ro.SqliteReadStatus.OK
        assert [row.idx for row in snap.rows] == list(
            range(watermark, watermark + take)
        )
        assert sizes == [size] * take and sum(sizes) <= 262_144
        read.extend(row.idx for row in snap.rows)
        watermark = snap.rows[-1].idx + 1
    assert read == list(range(20))


def test_oversized_row_does_not_consume_batch_bytes(
    wal: tuple[Path, sqlite3.Connection],
) -> None:
    db, writer = wal
    _ = writer.execute("UPDATE steps SET step_payload = zeroblob(101)")
    _ = writer.execute("INSERT INTO steps VALUES (1,15,3,zeroblob(100))")
    config = ro.SqliteReadConfig(max_batch_bytes=100)
    snap = ro.read_sqlite_snapshot(db, config=config)
    assert snap.status is ro.SqliteReadStatus.OK
    assert [(r.idx, r.blob_oversized, r.raw_byte_len) for r in snap.rows] == [
        (0, True, 101),
        (1, False, 100),
    ]


@pytest.mark.parametrize("mode", ("cancel", "deadline", "interrupt"))
def test_anchor_stops_inside_max_query(
    wal: tuple[Path, sqlite3.Connection], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    db, _ = wal
    seen: list[sqlite3.Connection | None] = []
    entered = False
    monkeypatch.setattr(ro, "monotonic", lambda: float(entered))

    def register(conn: sqlite3.Connection | None) -> None:
        seen.append(conn)
        if conn is not None:
            conn.set_trace_callback(on_sql)

    def on_sql(sql: str) -> None:
        nonlocal entered
        if "SELECT MAX(idx)" in sql:
            entered = True
            if mode == "interrupt":
                conn = seen[0]
                assert conn is not None
                conn.interrupt()

    hooks = ro.SqliteReadHooks(
        lambda: mode == "cancel" and entered, register, progress_ops=1
    )
    result = ro.read_sqlite_max_idx(
        db, hooks=hooks, deadline_s=0.5 if mode == "deadline" else None
    )
    assert entered and (result.status, result.max_idx) == (
        ro.SqliteReadStatus.CANCELLED,
        None,
    )
    _assert_closed(seen)


def test_expired_anchor_never_opens(
    wal: tuple[Path, sqlite3.Connection], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = wal

    def unexpected() -> sqlite3.Connection:
        raise AssertionError("expired read opened SQLite")

    monkeypatch.setattr(sqlite3, "connect", unexpected)
    monkeypatch.setattr(ro, "monotonic", lambda: 5.0)
    result = ro.read_sqlite_max_idx(db, deadline_s=5.0)
    assert (result.status, result.max_idx) == (ro.SqliteReadStatus.CANCELLED, None)


def test_missing_db_returns_missing_status(tmp_path: Path) -> None:
    db = tmp_path / "absent.db"
    assert (
        ro.read_sqlite_snapshot(db, conv_dir=tmp_path).status
        is ro.SqliteReadStatus.MISSING
    )
    assert (
        ro.read_sqlite_max_idx(db, conv_dir=tmp_path).status
        is ro.SqliteReadStatus.MISSING
    )
