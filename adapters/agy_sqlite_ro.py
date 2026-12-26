"""Short-lived read-only queries against an admitted AGY conversation."""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Final
from urllib.parse import quote

from core.agy_reasoning_proto import (
    DEFAULT_MAX_STEP_BLOB_BYTES,
    ProtoExtractStatus,
    extract_step_reasoning_text,
)

_STEPS: Final = """
SELECT idx, status, length(step_payload) AS blob_len,
       CASE WHEN length(step_payload) <= ? THEN step_payload ELSE NULL END AS step_payload
FROM steps WHERE step_type = ? AND idx >= ? AND status IN (?, ?)
ORDER BY idx ASC LIMIT ?
"""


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
    max_rows: int = 16
    max_blob_bytes: int = DEFAULT_MAX_STEP_BLOB_BYTES
    step_type: int = 15
    statuses: tuple[int, int] = (8, 3)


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


def _path_status(db: Path, conv_dir: Path | None) -> SqliteReadStatus:
    if conv_dir is not None and db.parent != conv_dir:
        return SqliteReadStatus.UNSAFE_PATH
    if not db.is_absolute() or ".." in db.parts or db.suffix != ".db":
        return SqliteReadStatus.UNSAFE_PATH
    for part in reversed(db.parents):
        if not stat.S_ISDIR(part.lstat().st_mode):
            return SqliteReadStatus.UNSAFE_PATH
    if not stat.S_ISREG(db.lstat().st_mode):
        return SqliteReadStatus.UNSAFE_PATH
    return _sidecar_status(db)


def _sidecar_status(db: Path) -> SqliteReadStatus:
    for suffix in ("-wal", "-shm"):
        try:
            mode = db.with_name(db.name + suffix).lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            return SqliteReadStatus.UNSAFE_PATH
    return SqliteReadStatus.OK


def _fetch(
    db_path: Path,
    config: SqliteReadConfig,
    hooks: SqliteReadHooks,
    sql: str,
    params: tuple[int, ...],
) -> list[tuple[object, ...]]:
    register = hooks.register_conn
    conn = sqlite3.connect(
        f"file:{quote(str(db_path))}?mode=ro",
        uri=True,
        check_same_thread=False,
        timeout=max(0.001, config.busy_timeout_ms / 1000.0),
    )
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {int(config.busy_timeout_ms)}")
            if register is not None:
                register(conn)
            if hooks.is_cancelled is not None:
                conn.set_progress_handler(hooks.is_cancelled, hooks.progress_ops)
            hooks.check_cancelled()
            cursor.execute(sql, params)
            return cursor.fetchall()
        finally:
            cursor.close()
    finally:
        try:
            if register is not None:
                register(None)
        finally:
            conn.close()


def _sqlite_status(exc: sqlite3.Error) -> SqliteReadStatus:
    name = getattr(exc, "sqlite_errorname", "")
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        return SqliteReadStatus.BUSY
    if name == "SQLITE_INTERRUPT":
        return SqliteReadStatus.CANCELLED
    if name in ("SQLITE_ERROR", "SQLITE_NOTADB", "SQLITE_SCHEMA"):
        return SqliteReadStatus.INCOMPATIBLE
    return SqliteReadStatus.ERROR


def _read(
    db: Path,
    conv_dir: Path | None,
    config: SqliteReadConfig,
    hooks: SqliteReadHooks,
    query: tuple[str, tuple[int, ...]],
) -> tuple[SqliteReadStatus, list[tuple[object, ...]]]:
    try:
        status = _path_status(db, conv_dir)
        if status is not SqliteReadStatus.OK:
            return status, []
        return status, _fetch(db, config, hooks, *query)
    except FileNotFoundError:
        return SqliteReadStatus.MISSING, []
    except InterruptedError:
        return SqliteReadStatus.CANCELLED, []
    except (OSError, ValueError):
        return SqliteReadStatus.UNSAFE_PATH, []
    except sqlite3.Error as exc:
        return _sqlite_status(exc), []
    except OverflowError:
        return SqliteReadStatus.ERROR, []


def _decode(
    row: tuple[object, ...],
    config: SqliteReadConfig,
    cancelled: Callable[[], bool] | None,
) -> SqliteStepRow:
    idx, status, size, blob = row
    if not isinstance(idx, int) or not isinstance(status, int):
        raise ValueError
    if isinstance(size, int) and size > config.max_blob_bytes:
        oversized = ProtoExtractStatus.OVERSIZED
        return SqliteStepRow(idx, status, oversized, "", size, 0, True)
    if blob is not None and not isinstance(blob, bytes):
        raise ValueError
    result = extract_step_reasoning_text(
        blob,
        final=status == config.statuses[1],
        max_blob_bytes=config.max_blob_bytes,
        is_cancelled=cancelled,
    )
    if result.status is ProtoExtractStatus.CANCELLED:
        raise InterruptedError
    text = result.text
    return SqliteStepRow(
        idx, status, result.status, text, result.raw_byte_len, len(text.encode())
    )


def read_sqlite_snapshot(
    db_path: Path,
    *,
    watermark: int = 0,
    config: SqliteReadConfig = SqliteReadConfig(),
    conv_dir: Path | None = None,
    hooks: SqliteReadHooks = SqliteReadHooks(),
) -> SqliteSnapshot:
    if config.max_rows <= 0 or config.max_blob_bytes <= 0:
        return SqliteSnapshot(SqliteReadStatus.ERROR, (), "invalid_limits")
    cap, kind = config.max_blob_bytes, config.step_type
    params = (cap, kind, watermark, *config.statuses, config.max_rows)
    try:
        hooks.check_cancelled()
        status, raw = _read(db_path, conv_dir, config, hooks, (_STEPS, params))
        if status is not SqliteReadStatus.OK:
            return SqliteSnapshot(status, (), status.value)
        rows = []
        for row in raw:
            hooks.check_cancelled()
            rows.append(_decode(row, config, hooks.is_cancelled))
        hooks.check_cancelled()
        return SqliteSnapshot(status, tuple(rows))
    except InterruptedError:
        return SqliteSnapshot(SqliteReadStatus.CANCELLED, (), "cancelled")
    except ValueError:
        return SqliteSnapshot(SqliteReadStatus.INCOMPATIBLE, (), "invalid_step")


def read_sqlite_max_idx(
    db_path: Path,
    *,
    config: SqliteReadConfig = SqliteReadConfig(),
    conv_dir: Path | None = None,
) -> MaxIdxResult:
    query = ("SELECT MAX(idx) FROM steps", ())
    status, rows = _read(db_path, conv_dir, config, SqliteReadHooks(), query)
    if status is not SqliteReadStatus.OK:
        return MaxIdxResult(status, None, status.value)
    idx = rows[0][0]
    if idx is None:
        return MaxIdxResult(status, -1)
    if not isinstance(idx, int):
        return MaxIdxResult(SqliteReadStatus.INCOMPATIBLE, None, "invalid_idx")
    return MaxIdxResult(status, idx)
