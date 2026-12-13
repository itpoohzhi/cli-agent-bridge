"""Автоматически ротируемый JSONL-журнал usage-телеметрии по ходам (fail-open)."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core import defaults as D
from core.runtime_env import flag_enabled
from core.telemetry_contracts import EventRecordLike, SinkName, SinkState
from core.telemetry_sql import sanitize_scalar
from core.usage_schema import USAGE_LOG_FIELDS, USAGE_LOG_V2_OPTIONAL_FIELDS, resolve_usage_log_source_value


@dataclass(frozen=True)
class UsageLogConfig:
    """Параметры записи и ротации JSONL-лога использования токенов."""
    path: str
    max_bytes: int
    backup_count: int
    retention_days: int
    rotate_daily: bool
    enabled: bool | None = None

def _resolve_event_id(row_map: Mapping[str, Any], *, fallback_request_id: bool) -> str | None:
    for key in (("event_id", "_spool_id", "request_id") if fallback_request_id else ("event_id", "_spool_id")):
        if isinstance(clean := sanitize_scalar(row_map.get(key)), str) and clean:
            return clean
    return None


def row_to_usage_record(row_map: Mapping[str, Any]) -> dict[str, Any]:
    """Строка телеметрии -> 18 обязательных полей + присутствующие V2-поля и event_id."""
    record: dict[str, Any] = {}
    for field in USAGE_LOG_FIELDS:
        clean = sanitize_scalar(resolve_usage_log_source_value(row_map, field))
        record[field] = round(clean, 2) if field == "elapsed_ms" and isinstance(clean, float) else clean
    for field in USAGE_LOG_V2_OPTIONAL_FIELDS:
        if (clean := sanitize_scalar(resolve_usage_log_source_value(row_map, field))) is not None:
            record[field] = clean
    if (event_id := _resolve_event_id(row_map, fallback_request_id=False)) is not None:
        record["event_id"] = event_id
    return record

def _encode_rows(rows: Sequence[Any], col_names: Sequence[str] | None) -> list[bytes]:
    encoded: list[bytes] = []
    for row in rows:
        if isinstance(row, Mapping):
            mapping: Mapping[str, Any] = row
        elif col_names is not None and isinstance(row, (tuple, list)):
            mapping = dict(zip(col_names, row, strict=False))
        else:
            raise TypeError("row must be Mapping or tuple/list with col_names")
        encoded.append((json.dumps(row_to_usage_record(mapping), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    return encoded

def _read_tail_fd(fd: int, limit: int) -> list[bytes]:
    """Читает последние <= limit строк из fd чанками с конца (CLM-04)."""
    max_bytes = max(65536, limit * 8192)
    pos, nl_count, read_bytes, chunks = os.lseek(fd, 0, os.SEEK_END), 0, 0, []
    while pos > 0 and nl_count <= limit and read_bytes < max_bytes:
        step = min(8192, pos, max_bytes - read_bytes)
        pos -= step
        if not (chunk := os.pread(fd, step, pos)):
            break
        chunks.append(chunk)
        nl_count, read_bytes = nl_count + chunk.count(b"\n"), read_bytes + len(chunk)
    data = b"".join(reversed(chunks))
    return (data.partition(b"\n")[2] if pos > 0 else data).splitlines()[-limit:]


def tail_scan_event_ids(path: str, limit: int = 100) -> frozenset[str]:
    """Извлекает ключи event_id/request_id из последних <= limit валидных строк JSONL (O_NOFOLLOW + fstat)."""
    if limit <= 0:
        return frozenset()
    try:
        fd = os.open(os.path.expanduser(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC)
    except OSError:
        return frozenset()
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1):
            return frozenset()
        lines = _read_tail_fd(fd, limit)
    except OSError:
        return frozenset()
    finally:
        os.close(fd)
    keys: set[str] = set()
    for raw in lines:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(obj, Mapping):
            key = obj.get("event_id") if isinstance(obj.get("event_id"), str) and obj.get("event_id") else obj.get("request_id")
            if isinstance(key, str) and key:
                keys.add(key)
    return frozenset(keys)


class RotatingUsageLogWriter:
    """Потокобезопасный fail-open JSONL-writer с ротацией по размеру, суткам и TTL."""
    def __init__(self, cfg: UsageLogConfig) -> None:
        self._cfg = cfg
        self._path = os.path.expanduser(cfg.path)
        self._lock = threading.Lock()
        self._stats: dict[str, int] = {"written": 0, "rotations": 0, "pruned_files": 0, "usage_log_errors": 0}
        self._active_day: str | None = None
        self._last_error: str = ""
    def is_enabled(self) -> bool:
        return flag_enabled("BRIDGE_USAGE_LOG_ENABLED") if self._cfg.enabled is None else bool(self._cfg.enabled)
    def write_rows(self, rows: Sequence[Any], col_names: Sequence[str] | None = None) -> int:
        """Записывает пачку строк в JSONL с авторотацией; при ошибках не бросает."""
        if not self.is_enabled() or not rows:
            return 0
        try:
            lines = _encode_rows(rows, col_names)
            with self._lock:
                written = self._write_locked(lines)
                self._last_error = ""
                return written
        except Exception as exc:
            with self._lock:
                self._stats["usage_log_errors"] += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
            return 0
    def recover_tail_keys(self, limit: int = 100) -> frozenset[str]:
        with self._lock:
            return tail_scan_event_ids(self._path, limit)
    def status_snapshot(self) -> dict[str, Any]:
        enabled = self.is_enabled()
        with self._lock:
            stats, last_error = dict(self._stats), self._last_error
        return {
            "enabled": enabled, "state": SinkState.ACTIVE.value if enabled else SinkState.DISABLED.value,
            "errors": stats["usage_log_errors"], "last_error": last_error, "path": self._path,
            "max_bytes": self._cfg.max_bytes, "backup_count": self._cfg.backup_count, "retention_days": self._cfg.retention_days, **stats,
        }
    def close(self) -> None: ...
    def _prepare_day_locked(self, now_day: str) -> int:
        parent = os.path.dirname(self._path)
        if parent and not os.path.exists(parent):
            os.makedirs(parent, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        try:
            st = os.stat(self._path)
            size, file_day = st.st_size, time.strftime("%Y-%m-%d", time.gmtime(st.st_mtime))
        except FileNotFoundError:
            size, file_day = 0, None
        if self._cfg.rotate_daily and size > 0 and ({file_day, self._active_day} - {None, now_day}):
            self._rotate_locked()
            return 0
        return size
    def _rotate_locked(self) -> None:
        backups = max(0, self._cfg.backup_count)
        if backups == 0 and os.path.exists(self._path):
            os.unlink(self._path)
            self._stats["rotations"] += 1
            return
        for idx in range(backups - 1, -1, -1):
            src, dst = (self._path if idx == 0 else f"{self._path}.{idx}"), f"{self._path}.{idx + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
                os.chmod(dst, 0o600)
                if idx == 0:
                    self._stats["rotations"] += 1
    def _prune_archives_locked(self, now_ts: float) -> None:
        parent, prefix = os.path.dirname(self._path) or ".", f"{os.path.basename(self._path)}."
        backups, retention = max(0, self._cfg.backup_count), self._cfg.retention_days
        cutoff = now_ts - retention * 86400.0 if retention > 0 else None
        for entry in os.scandir(parent):
            suffix = entry.name[len(prefix):] if entry.name.startswith(prefix) else ""
            if not suffix.isdigit() or not entry.is_file(follow_symlinks=False):
                continue
            if int(suffix) > backups or (cutoff is not None and entry.stat(follow_symlinks=False).st_mtime < cutoff):
                os.unlink(entry.path)
                self._stats["pruned_files"] += 1
    def _write_locked(self, lines: list[bytes]) -> int:
        now_ts = time.time()
        now_day = time.strftime("%Y-%m-%d", time.gmtime(now_ts))
        size, payload, max_bytes = self._prepare_day_locked(now_day), b"".join(lines), max(1, self._cfg.max_bytes)
        for chunk in ([payload] if len(payload) <= max_bytes else lines):
            if size > 0 and size + len(chunk) > max_bytes:
                self._rotate_locked()
                size = 0
            with os.fdopen(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as handle:
                os.chmod(self._path, 0o600)
                handle.write(chunk)
            size += len(chunk)
        self._active_day = now_day
        self._stats["written"] += len(lines)
        self._prune_archives_locked(now_ts)
        return len(lines)


class UsageLogSinkAdapter:
    """Адаптер RotatingUsageLogWriter к SinkAdapterProtocol (SinkName.USAGE_JSONL)."""
    def __init__(self, writer: RotatingUsageLogWriter) -> None:
        self._writer = writer
        self._last_status = SinkState.ACTIVE.value if writer.is_enabled() else SinkState.DISABLED.value
    @property
    def sink_name(self) -> SinkName: return SinkName.USAGE_JSONL
    @property
    def state(self) -> SinkState: return SinkState.ACTIVE if self._writer.is_enabled() else SinkState.DISABLED
    @property
    def last_status(self) -> str: return self._last_status if self._writer.is_enabled() else SinkState.DISABLED.value
    def recover_tail_keys(self, limit: int = 100) -> frozenset[str]: return self._writer.recover_tail_keys(limit)
    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        if not self._writer.is_enabled():
            self._last_status = SinkState.DISABLED.value
            return 0
        if not events:
            self._last_status = SinkState.ACTIVE.value
            return 0
        before = int(self._writer.status_snapshot()["usage_log_errors"])
        written = self._writer.write_rows([self._with_event_id(ev) for ev in events])
        self._last_status = "error" if int(self._writer.status_snapshot()["usage_log_errors"]) > before else SinkState.ACTIVE.value
        return written
    def status_snapshot(self) -> dict[str, Any]:
        snap = self._writer.status_snapshot()
        snap["sink"], snap["last_status"] = self.sink_name.value, self.last_status
        return snap
    @staticmethod
    def _with_event_id(event: EventRecordLike) -> EventRecordLike:
        eid = _resolve_event_id(event, fallback_request_id=True)
        return event if eid is None or event.get("event_id") == eid else {**event, "event_id": eid}


def create_usage_log_writer(cfg: Mapping[str, Any] | None = None) -> RotatingUsageLogWriter:
    """Создаёт RotatingUsageLogWriter из явного конфига, env или defaults."""
    opts, en = cfg or {}, (cfg or {}).get("usage_log_enabled")
    def _i(k: str, e: str) -> int: return int(opts[k] if k in opts else D.get_env_int(e, getattr(D, e)))
    return RotatingUsageLogWriter(UsageLogConfig(
        path=str(opts.get("usage_log_path", D.get_env_str("BRIDGE_USAGE_LOG_PATH", D.BRIDGE_USAGE_LOG_PATH))),
        max_bytes=_i("usage_log_max_bytes", "BRIDGE_USAGE_LOG_MAX_BYTES"),
        backup_count=_i("usage_log_backup_count", "BRIDGE_USAGE_LOG_BACKUP_COUNT"),
        retention_days=_i("usage_log_retention_days", "BRIDGE_USAGE_LOG_RETENTION_DAYS"),
        rotate_daily=bool(opts.get("usage_log_rotate_daily", D.get_env_bool("BRIDGE_USAGE_LOG_ROTATE_DAILY", D.BRIDGE_USAGE_LOG_ROTATE_DAILY))),
        enabled=None if en is None else bool(en),
    ))


__all__: tuple[str, ...] = ("USAGE_LOG_FIELDS", "UsageLogConfig", "RotatingUsageLogWriter", "UsageLogSinkAdapter", "row_to_usage_record", "tail_scan_event_ids", "create_usage_log_writer")
