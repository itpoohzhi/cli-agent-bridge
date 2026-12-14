"""Изолированный индексатор сессий: только агрегаты, без текстов и секретов."""

from __future__ import annotations
import errno
import importlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import IO
from core.telemetry_config import TelemetryRuntimeConfig, resolve_session_index_db_path
from core.telemetry_contracts import SessionIndexSummary

type Decompressor = Callable[[IO[bytes]], IO[bytes]]
_DDL = (
    "CREATE TABLE IF NOT EXISTS sessions_meta (rel_path TEXT PRIMARY KEY,"
    "session_id TEXT NOT NULL,size_bytes INTEGER NOT NULL,mtime_ns INTEGER NOT NULL,"
    "event_count INTEGER NOT NULL,error_count INTEGER NOT NULL,first_ts REAL NOT NULL,"
    "last_ts REAL NOT NULL,indexed_at REAL NOT NULL)")
def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath((root, os.path.realpath(path))) == root
    except ValueError:
        return False

def _timestamp(value: object) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(float(value)) else None

def _event_fields(event: dict[str, object], session_id: str) -> tuple[str, int, float | None]:
    keys = ("session_id", "sessionId", "sessionID", "id")
    value = next((v for k in keys if isinstance(v := event.get(k), str)
                  and re.fullmatch(r"[\w.:-]{1,128}", v)), session_id)
    ts = next((ts for key in ("ts_epoch", "timestamp", "ts", "time", "created_at", "createdAt")
               if (ts := _timestamp(event.get(key))) is not None), None)
    return str(value), int(any(event.get(k) is True for k in ("is_error", "isError"))), ts

def _bump_counter(store: SessionIndexStore, name: str, amount: int = 1) -> None:
    with store._lock:
        setattr(store, name, getattr(store, name) + amount)

def _aggregate(lines: Iterator[bytes] | Iterator[str], rel_path: str) -> tuple[str, int, int, float, float]:
    session_id = os.path.basename(rel_path).removesuffix(".zstd").removesuffix(".zst").removesuffix(".jsonl")
    count = errors = 0
    first = last = 0.0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            errors += 1
            continue
        count += 1
        session_id, error, ts = _event_fields(event, session_id)
        errors += error
        if ts is not None:
            first, last = (min(first, ts), max(last, ts)) if first else (ts, ts)
    return session_id, count, errors, first, last

@contextmanager
def _cli_zstd(raw: IO[bytes]) -> Iterator[IO[bytes]]:
    process = subprocess.Popen(
        ["zstd", "-dc", "--stdout"], stdin=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    assert process.stdout is not None
    try:
        yield process.stdout
        while process.stdout.read(io.DEFAULT_BUFFER_SIZE):
            pass
        process.wait(timeout=1.0)
        if process.returncode != 0:
            raise ValueError(f"zstd decompression failed: exit {process.returncode}")
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=1.0)
        raise
    finally:
        process.stdout.close()
class SessionIndexStore:
    """SQLite с агрегатами JSONL; чтение только внутри sessions_dir."""
    def __init__(self, cfg: TelemetryRuntimeConfig, decompressor: Decompressor | None = None) -> None:
        self._enabled, self._decompressor = cfg.session_index_enabled, decompressor
        self._root_path = os.path.abspath(os.path.expanduser(cfg.sessions_dir))
        self._root = os.path.realpath(self._root_path)
        self.db_path = resolve_session_index_db_path(cfg, "")
        if os.path.basename(self.db_path) == "bridge_telemetry.duckdb":
            raise ValueError("session index requires its own SQLite database")
        self._lock, self._scan_lock = threading.Lock(), threading.Lock()
        self.scanned_files = self.indexed_sessions = self.skipped_unchanged = 0
        self.symlink_rejected = self.error_count = self.last_scan_ts = 0
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), mode=0o700, exist_ok=True)
        with os.fdopen(os.open(self.db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb") as db_file:
            os.fchmod(db_file.fileno(), 0o600)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.executescript(f"PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; {_DDL}")
        row = self._conn.execute("SELECT COUNT(*) FROM sessions_meta").fetchone()
        self.indexed_sessions = row[0] if row else 0
    _bump = _bump_counter
    def _safe_stat(self, path: str) -> os.stat_result | None:
        try:
            info = os.lstat(path)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                self._bump("symlink_rejected" if exc.errno == errno.ELOOP else "error_count")
            return None
        if stat.S_ISLNK(info.st_mode) or not _inside(self._root, path):
            self._bump("symlink_rejected")
            return None
        return info
    def _walk(self, directory: str, rel_dir: str, seen: set[str]) -> bool:
        if not _inside(self._root, directory):
            self._bump("symlink_rejected")
            return False
        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            self._bump("symlink_rejected" if exc.errno == errno.ELOOP else "error_count")
            return False
        try:
            opened, current = os.fstat(fd), self._safe_stat(directory)
            if current is None or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                return False
            names = os.listdir(fd)
        except OSError:
            self._bump("error_count")
            return False
        finally:
            os.close(fd)
        complete = True
        for name in names:
            path, rel = os.path.join(directory, name), os.path.join(rel_dir, name)
            info = self._safe_stat(path)
            if info is None:
                continue
            if stat.S_ISDIR(info.st_mode):
                complete = self._walk(path, rel, seen) and complete
            elif stat.S_ISREG(info.st_mode) and rel.endswith((".jsonl", ".jsonl.zst", ".jsonl.zstd")):
                seen.add(rel)
                self._index_file(path, rel, info)
        return complete
    def _index_file(self, path: str, rel_path: str, info: os.stat_result) -> None:
        self._bump("scanned_files")
        row = self._conn.execute("SELECT size_bytes, mtime_ns FROM sessions_meta WHERE rel_path = ?", (rel_path,)).fetchone()
        if row is not None and tuple(row) == (info.st_size, info.st_mtime_ns):
            self._bump("skipped_unchanged")
            return
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        except OSError as exc:
            self._bump("symlink_rejected" if exc.errno == errno.ELOOP else "error_count")
            return
        with os.fdopen(fd, "rb") as raw:
            opened, current = os.fstat(raw.fileno()), self._safe_stat(path)
            same = current is not None and (
                opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns
            ) == (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
            if not same or not _inside(self._root, path):
                self._bump("error_count")
                return
            try:
                with self._stream(raw, rel_path.endswith((".zst", ".zstd"))) as lines:
                    values = _aggregate(lines, rel_path)
            except Exception:  # noqa: BLE001 - битый файл не останавливает обход
                self._bump("error_count")
                return
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO sessions_meta VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rel_path, values[0], opened.st_size, opened.st_mtime_ns, *values[1:], time.time()),
            )
        self._bump("error_count", values[2])
        if row is None:
            self._bump("indexed_sessions")
    @contextmanager
    def _stream(self, raw: IO[bytes], compressed: bool) -> Iterator[Iterator[bytes] | Iterator[str]]:
        if not compressed:
            yield iter(raw)
            return
        reader = self._decompressor(raw) if self._decompressor else None
        if reader is None and self._decompressor is None:
            for name in ("compression.zstd", "zstandard"):
                try:
                    module = importlib.import_module(name)
                    factory = getattr(module, "ZstdFile", None)
                    if factory:
                        reader = factory(raw, "rb")
                        break
                    reader = module.ZstdDecompressor().stream_reader(raw, closefd=False)
                except (ImportError, AttributeError):
                    continue
                with io.TextIOWrapper(reader, encoding="utf-8", errors="replace") as text:
                    yield iter(text)
                return
        with _cli_zstd(raw) if reader is None else reader as stream:
            yield iter(stream)
    def prune_missing(self, seen: set[str] | None = None) -> None:
        """Удаляет записи удалённых или ротированных файлов."""
        if seen is None:
            seen, root = set(), self._safe_stat(self._root_path)
            if root is not None and stat.S_ISDIR(root.st_mode):
                self._walk(self._root_path, "", seen)
        rows = self._conn.execute("SELECT rel_path FROM sessions_meta").fetchall()
        missing = [(row[0],) for row in rows if row[0] not in seen]
        if missing:
            with self._conn:
                self._conn.executemany("DELETE FROM sessions_meta WHERE rel_path = ?", missing)
            self._bump("indexed_sessions", -len(missing))
    def scan_once(self) -> SessionIndexSummary:
        with self._scan_lock:
            root = self._safe_stat(self._root_path)
            seen: set[str] = set()
            complete = root is not None and stat.S_ISDIR(root.st_mode) and self._walk(
                self._root_path, "", seen
            )
            if complete or not os.path.lexists(self._root_path):
                self.prune_missing(seen)
            with self._lock:
                self.last_scan_ts = time.time()
            return self.summary()
    def summary(self) -> SessionIndexSummary:
        try:
            db_bytes = os.path.getsize(self.db_path)
        except OSError:
            db_bytes = 0
        with self._lock:
            return SessionIndexSummary(
                self._enabled, self.scanned_files, self.indexed_sessions, self.skipped_unchanged,
                self.symlink_rejected, self.error_count, db_bytes, self.last_scan_ts,
            )
    def close(self) -> None:
        with self._scan_lock:
            self._conn.close()
class SessionIndexWorker:
    """Daemon-поток; get_summary не ждёт I/O сканирования."""
    def __init__(
        self, cfg: TelemetryRuntimeConfig,
        summary_cb: Callable[[SessionIndexSummary], None], decompressor: Decompressor | None = None,
    ) -> None:
        self._store = SessionIndexStore(cfg, decompressor)
        self._callback, self._interval = summary_cb, cfg.session_index_interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if cfg.session_index_enabled:
            self._thread = threading.Thread(target=self._run, name="session-index", daemon=True)
            self._thread.start()
    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._callback(self._store.scan_once())
                self._stop.wait(self._interval)
        finally:
            self._store.close()
    def get_summary(self) -> SessionIndexSummary:
        return self._store.summary()
    def scan_once(self) -> SessionIndexSummary:
        return self._store.scan_once()
    def quiesce(self, timeout_s: float = 1.0) -> bool:
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout_s)
        return not self._thread.is_alive()
    def close(self, timeout_s: float = 1.0) -> None:
        if self.quiesce(timeout_s) and self._thread is None:
            self._store.close()
