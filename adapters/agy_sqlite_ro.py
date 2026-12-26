"""Short-lived read-only queries against an admitted AGY conversation."""

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path
from time import monotonic
from typing import cast

from core.agy_reasoning_proto import (
    DEFAULT_MAX_STEP_BLOB_BYTES,
    ProtoExtractStatus,
    extract_step_reasoning_text,
)

_MAX_ROWS, _MAX_BYTES = 16, DEFAULT_MAX_STEP_BLOB_BYTES
_FILTER = "FROM steps WHERE step_type = ? AND idx >= ? AND status IN (?, ?)"
_LENGTH = "CASE typeof(step_payload) WHEN 'blob' THEN length(step_payload) WHEN 'null' THEN NULL ELSE -1 END"
type _Query[T] = Callable[[sqlite3.Connection], T]
type _Metadata = tuple[object, object, int | None]


class SqliteReadStatus(str, Enum):
    OK = "ok"
    MISSING = "missing"
    BUSY = "busy"
    UNSAFE_PATH = "unsafe_path"
    INCOMPATIBLE = "incompatible"
    CANCELLED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SqliteReadConfig:
    busy_timeout_ms: int = 30
    max_rows: int = _MAX_ROWS
    max_blob_bytes: int = _MAX_BYTES
    step_type: int = 15
    statuses: tuple[int, int] = (8, 3)
    max_batch_bytes: int = _MAX_BYTES


@dataclass(frozen=True, slots=True)
class SqliteStepRow:
    idx: int
    status: int
    extract_status: ProtoExtractStatus
    text: str
    raw_byte_len: int
    text_byte_len: int
    blob_oversized: bool = False


@dataclass(frozen=True, slots=True)
class SqliteSnapshot:
    status: SqliteReadStatus
    rows: tuple[SqliteStepRow, ...]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class MaxIdxResult:
    status: SqliteReadStatus
    max_idx: int | None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class SqliteReadHooks:
    is_cancelled: Callable[[], bool] | None = None
    register_conn: Callable[[sqlite3.Connection | None], None] | None = None
    progress_ops: int = 1000

    def check_cancelled(self) -> None:
        if self.is_cancelled is not None and self.is_cancelled():
            raise InterruptedError


_DEFAULT_CONFIG, _DEFAULT_HOOKS = SqliteReadConfig(), SqliteReadHooks()


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _file_id(
    name: str | Path, parent: int | None, kind: int = stat.S_IFREG
) -> tuple[int, int] | None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_IFMT(info.st_mode) != kind:
        raise PermissionError
    return _identity(info)


def _open_parent(path: Path, stack: ExitStack) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd, uid = os.open(path.anchor, flags), os.geteuid()
    _ = stack.callback(os.close, fd)
    for part in path.parts[1:]:
        info = os.fstat(fd)
        shared = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        if part == ".." or info.st_uid not in (0, uid) or shared:
            raise PermissionError
        fd = os.open(part, flags, dir_fd=fd)
        _ = stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != uid or info.st_mode & 0o022:
        raise PermissionError
    return fd


def _admit(db: Path, conv_dir: Path | None, stack: ExitStack) -> Callable[[], None]:
    absolute = db.is_absolute()
    if not absolute or db.suffix != ".db" or db.parent != (conv_dir or db.parent):
        raise PermissionError
    parent = _open_parent(db.parent, stack)
    directory = _identity(os.fstat(parent))
    names = (db.name + suffix for suffix in ("", "-wal", "-shm", "-journal"))
    files = {name: _file_id(name, parent) for name in names}
    if files[db.name] is None:
        raise FileNotFoundError
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(db.name, flags, dir_fd=parent)
    except FileNotFoundError as exc:
        raise PermissionError from exc
    _ = stack.callback(os.close, fd)
    if files[db.name] != _identity(os.fstat(fd)):
        raise PermissionError

    def verify() -> None:
        if _file_id(db.parent, None, stat.S_IFDIR) != directory:
            raise PermissionError
        for name, before in files.items():
            current = _file_id(name, parent)
            if before is not None and current != before:
                raise PermissionError
            files[name] = current

    return verify


def _fetch[T](
    db: Path,
    conv_dir: Path | None,
    timeout: float,
    hooks: SqliteReadHooks,
    query: _Query[T],
) -> T:
    with ExitStack() as stack:
        verify = _admit(db, conv_dir, stack)
        try:
            uri = db.as_uri() + "?mode=ro"
            conn = sqlite3.connect(
                uri, uri=True, check_same_thread=False, timeout=timeout
            )
            _ = stack.callback(conn.close)
            verify()
            if (register := hooks.register_conn) is not None:
                _ = stack.callback(register, None)
                register(conn)
            conn.set_progress_handler(hooks.is_cancelled, max(1, hooks.progress_ops))
            hooks.check_cancelled()
            if conn.execute("PRAGMA database_list").fetchone()[2] != str(db):
                raise PermissionError
            _ = conn.execute("BEGIN")
            return query(conn)
        finally:
            verify()


def _read[T](
    db: Path,
    conv_dir: Path | None,
    timeout: float,
    hooks: SqliteReadHooks,
    query: _Query[T],
) -> tuple[SqliteReadStatus, T | None]:
    try:
        hooks.check_cancelled()
        result = _fetch(db, conv_dir, max(0, timeout), hooks, query)
        hooks.check_cancelled()
        return SqliteReadStatus.OK, result
    except FileNotFoundError:
        return SqliteReadStatus.MISSING, None
    except InterruptedError:
        return SqliteReadStatus.CANCELLED, None
    except (OSError, AttributeError, NotImplementedError):
        return SqliteReadStatus.UNSAFE_PATH, None
    except ValueError:
        return SqliteReadStatus.INCOMPATIBLE, None
    except (sqlite3.Error, OverflowError) as exc:
        name = getattr(exc, "sqlite_errorname", "")
        if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            return SqliteReadStatus.BUSY, None
        if name == "SQLITE_INTERRUPT":
            return SqliteReadStatus.CANCELLED, None
        if name in ("SQLITE_ERROR", "SQLITE_NOTADB", "SQLITE_SCHEMA"):
            return SqliteReadStatus.INCOMPATIBLE, None
        return SqliteReadStatus.ERROR, None


def _steps(
    conn: sqlite3.Connection, cfg: SqliteReadConfig, start: int, hooks: SqliteReadHooks
) -> SqliteSnapshot:
    batch = min(cfg.max_batch_bytes, _MAX_BYTES)
    if cfg.max_blob_bytes > _MAX_BYTES:
        batch = max(cfg.max_batch_bytes, cfg.max_blob_bytes)
    cap = min(cfg.max_blob_bytes, batch)
    params = (cfg.step_type, start, *cfg.statuses)
    limit = min(cfg.max_rows, _MAX_ROWS)
    sql = f"SELECT idx, status, {_LENGTH} {_FILTER} ORDER BY idx ASC LIMIT ?"
    bounded = "substr(CAST(step_payload AS BLOB), 1, ?)"
    payload = f"SELECT {bounded} {_FILTER} AND idx = ? LIMIT 1"
    extract = partial(extract_step_reasoning_text, is_cancelled=hooks.is_cancelled)
    rows: list[SqliteStepRow] = []
    with closing(conn.execute(sql, (*params, limit))) as cursor:
        for idx, status, size in cast(Iterator[_Metadata], cursor):
            if any((not isinstance(idx, int), not isinstance(status, int), size == -1)):
                raise ValueError
            idx, status, size = cast(tuple[int, int, int], (idx, status, size or 0))
            if size > cap:
                oversized = ProtoExtractStatus.OVERSIZED
                rows.append(SqliteStepRow(idx, status, oversized, "", size, 0, True))
                continue
            if size > batch:
                reason = "budget_deferred"
                return SqliteSnapshot(SqliteReadStatus.OK, tuple(rows), reason)
            hooks.check_cancelled()
            args = (size, *params, idx)
            part = cast(tuple[bytes | None], conn.execute(payload, args).fetchone())
            batch -= size
            item = extract(part[0], final=status == cfg.statuses[1], max_blob_bytes=cap)
            if item.status is ProtoExtractStatus.CANCELLED:
                raise InterruptedError
            text, raw = item.text, item.raw_byte_len
            row = SqliteStepRow(idx, status, item.status, text, raw, len(text.encode()))
            rows.append(row)
    return SqliteSnapshot(SqliteReadStatus.OK, tuple(rows))


def read_sqlite_snapshot(
    db_path: Path,
    *,
    watermark: int = 0,
    config: SqliteReadConfig = _DEFAULT_CONFIG,
    conv_dir: Path | None = None,
    hooks: SqliteReadHooks = _DEFAULT_HOOKS,
) -> SqliteSnapshot:
    def query(conn: sqlite3.Connection) -> SqliteSnapshot:
        try:
            return _steps(conn, config, watermark, hooks)
        except ValueError:
            return SqliteSnapshot(SqliteReadStatus.INCOMPATIBLE, (), "invalid_step")

    if min(config.max_rows, config.max_blob_bytes, config.max_batch_bytes) <= 0:
        return SqliteSnapshot(SqliteReadStatus.ERROR, (), "invalid_limits")
    status, snap = _read(db_path, conv_dir, config.busy_timeout_ms / 1000, hooks, query)
    return snap or SqliteSnapshot(status, (), status.value)


def read_sqlite_max_idx(
    db_path: Path,
    *,
    config: SqliteReadConfig = _DEFAULT_CONFIG,
    conv_dir: Path | None = None,
    hooks: SqliteReadHooks | None = None,
    deadline_s: float | None = None,
) -> MaxIdxResult:
    """Read an anchor under an optional absolute monotonic deadline."""
    hooks = hooks or _DEFAULT_HOOKS
    timeout = config.busy_timeout_ms / 1000
    if deadline_s is not None:
        timeout = min(timeout, deadline_s - monotonic())
        cancelled = hooks.is_cancelled

        def expired() -> bool:
            return monotonic() >= deadline_s or bool(cancelled and cancelled())

        hooks = SqliteReadHooks(expired, hooks.register_conn, hooks.progress_ops)

    def query(conn: sqlite3.Connection) -> object:
        return cast(
            tuple[object], conn.execute("SELECT MAX(idx) FROM steps").fetchone()
        )[0]

    status, idx = _read(db_path, conv_dir, timeout, hooks, query)
    if status is not SqliteReadStatus.OK:
        return MaxIdxResult(status, None, status.value)
    if idx is None or isinstance(idx, int):
        return MaxIdxResult(status, -1 if idx is None else idx)
    return MaxIdxResult(SqliteReadStatus.INCOMPATIBLE, None, "invalid_idx")
