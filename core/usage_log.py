"""Автоматически ротируемый JSONL-журнал usage-телеметрии по ходам (fail-open)."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from core import defaults as D
from core.runtime_env import flag_enabled
from core.telemetry_contracts import EventRecordLike, SinkName, SinkState
from core.telemetry_sql import sanitize_scalar
from core.usage_schema import USAGE_LOG_FIELDS, USAGE_LOG_V2_OPTIONAL_FIELDS, resolve_usage_log_source_value

# fmt: off

@dataclass(frozen=True)
class UsageLogConfig:
    """Параметры записи и ротации JSONL-лога использования токенов."""
    path: str; max_bytes: int; backup_count: int; retention_days: int; rotate_daily: bool; enabled: bool | None = None  # noqa: E702
def _resolve_event_id(row_map: Mapping[str, object], *, fallback_request_id: bool) -> str | None:
    for key in (("event_id", "_spool_id", "request_id") if fallback_request_id else ("event_id", "_spool_id")):
        if isinstance(clean := cast(object, sanitize_scalar(row_map.get(key))), str) and clean:
            return clean
    return None

def row_to_usage_record(row_map: Mapping[str, object]) -> dict[str, object]:
    """Строка телеметрии -> 18 обязательных полей + присутствующие V2-поля и event_id."""
    vals = {f: cast(object, sanitize_scalar(resolve_usage_log_source_value(row_map, f))) for f in USAGE_LOG_FIELDS}
    if isinstance(vals.get("elapsed_ms"), float):
        vals["elapsed_ms"] = round(cast(float, vals["elapsed_ms"]), 2)
    for field in USAGE_LOG_V2_OPTIONAL_FIELDS:
        clean = cast(object, sanitize_scalar(resolve_usage_log_source_value(row_map, field)))
        if field == "finish_reason" and (not isinstance(clean, str) or not clean):
            continue
        if clean is not None:
            vals[field] = clean
    if (event_id := _resolve_event_id(row_map, fallback_request_id=False)) is not None:
        vals["event_id"] = event_id
    return vals

def _encode_rows(rows: Sequence[object], col_names: Sequence[str] | None) -> list[bytes]:
    encoded: list[bytes] = []
    for row in rows:
        if isinstance(row, Mapping):
            mapping = cast(Mapping[str, object], row)
        elif col_names is not None and isinstance(row, (tuple, list)):
            mapping = dict(zip(col_names, cast(Sequence[object], row), strict=False))
        else:
            raise TypeError("row must be Mapping or tuple/list with col_names")
        encoded.append((json.dumps(row_to_usage_record(mapping), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    return encoded

_TAIL_CHUNK_BYTES = 65536
_TAIL_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)

def _read_tail_lines(path: str, limit: int) -> list[bytes]:
    """Читает последние <= limit строк регулярного файла (O_NONBLOCK + O_NOFOLLOW + fstat) без byte-cap."""
    try:
        fd = os.open(os.path.expanduser(path), _TAIL_OPEN_FLAGS)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1):
            return []
        pos, nl_count, chunks = os.lseek(fd, 0, os.SEEK_END), 0, list[bytes]()
        while pos > 0 and nl_count <= limit:
            step = min(_TAIL_CHUNK_BYTES, pos)
            pos -= step
            if not (chunk := os.pread(fd, step, pos)):
                break
            chunks.append(chunk)
            nl_count += chunk.count(b"\n")
        data = b"".join(reversed(chunks))
        return (data.partition(b"\n")[2] if pos > 0 else data).splitlines()[-limit:]
    except OSError:
        return []
    finally:
        os.close(fd)
def _extract_event_key(raw: bytes) -> str | None:
    try:
        obj = cast(object, json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        return None
    mapping: Mapping[str, object] = cast(Mapping[str, object], obj) if isinstance(obj, dict) else {}
    ev = mapping.get("event_id")
    key = ev if isinstance(ev, str) and ev else mapping.get("request_id")
    return key if isinstance(key, str) and key else None
def _archive_suffix(name: str, prefix: str, backup_count: int) -> bool:
    suffix = name[len(prefix):]
    return name.startswith(prefix) and suffix.isascii() and suffix.isdigit() and suffix == str(int(suffix)) and 1 <= int(suffix) <= backup_count
def _candidate_tail_paths(path: str, backup_count: int) -> list[str]:
    base = os.path.expanduser(path)
    if backup_count <= 0:
        return [base]
    parent, prefix = os.path.dirname(base) or ".", f"{os.path.basename(base)}."
    try:
        with os.scandir(parent) as entries:
            archives = sorted((int(e.name[len(prefix):]), e.path) for e in entries if _archive_suffix(e.name, prefix, backup_count))
    except OSError:
        return [base]
    return [base, *(p for _, p in archives)]
def tail_scan_event_ids(path: str, limit: int = 100, *, backup_count: int = 0) -> frozenset[str]:
    """Извлекает <= limit свежих ключей из active + архивов (O_NONBLOCK + O_NOFOLLOW + fstat)."""
    keys: set[str] = set()
    for candidate in (_candidate_tail_paths(path, backup_count) if limit > 0 else ()):
        for raw in reversed(_read_tail_lines(candidate, limit)):
            if (key := _extract_event_key(raw)) is not None:
                keys.add(key)
                if len(keys) >= limit:
                    return frozenset(keys)
    return frozenset(keys)

class RotatingUsageLogWriter:
    """Потокобезопасный fail-open JSONL-writer с ротацией по размеру, суткам и TTL."""
    def __init__(self, cfg: UsageLogConfig) -> None:
        self._cfg: UsageLogConfig = cfg
        self._path: str = os.path.expanduser(cfg.path)
        self._lock: threading.Lock = threading.Lock()
        self._stats: dict[str, int] = {"written": 0, "rotations": 0, "pruned_files": 0, "usage_log_errors": 0}
        self._active_day: str | None = None
        self._last_error: str = ""
    def is_enabled(self) -> bool:
        return flag_enabled("BRIDGE_USAGE_LOG_ENABLED") if self._cfg.enabled is None else bool(self._cfg.enabled)
    def write_rows(self, rows: Sequence[object], col_names: Sequence[str] | None = None) -> int:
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
            return tail_scan_event_ids(self._path, limit, backup_count=self._cfg.backup_count)
    def status_snapshot(self) -> dict[str, object]:
        enabled = self.is_enabled()
        with self._lock:
            stats, last_error = dict(self._stats), self._last_error
        return {"enabled": enabled, "state": (SinkState.ACTIVE if enabled else SinkState.DISABLED).value, "errors": stats["usage_log_errors"], "last_error": last_error, "path": self._path, "max_bytes": self._cfg.max_bytes, "backup_count": self._cfg.backup_count, "retention_days": self._cfg.retention_days, **stats}
    def close(self) -> None: ...
    def _prepare_day_locked(self, now_day: str) -> int:
        if parent := os.path.dirname(self._path):
            os.makedirs(parent, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            return 0
        file_day = time.strftime("%Y-%m-%d", time.gmtime(st.st_mtime))
        if self._cfg.rotate_daily and st.st_size > 0 and ({file_day, self._active_day} - {None, now_day}):
            self._rotate_locked()
            return 0
        return st.st_size
    def _rotate_locked(self) -> None:
        backups = max(0, self._cfg.backup_count)
        if backups == 0:
            if os.path.exists(self._path):
                os.unlink(self._path)
                self._stats["rotations"] += 1
            return
        for idx in range(backups - 1, -1, -1):
            src, dst = (self._path if idx == 0 else f"{self._path}.{idx}"), f"{self._path}.{idx + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
                os.chmod(dst, 0o600)
                self._stats["rotations"] += int(idx == 0)
    def _prune_archives_locked(self, now_ts: float) -> None:
        parent, prefix = os.path.dirname(self._path) or ".", f"{os.path.basename(self._path)}."
        backups, retention = max(0, self._cfg.backup_count), self._cfg.retention_days
        cutoff = now_ts - retention * 86400.0 if retention > 0 else None
        for entry in os.scandir(parent):
            suffix = entry.name[len(prefix):] if entry.name.startswith(prefix) else ""
            if suffix.isdigit() and entry.is_file(follow_symlinks=False) and (int(suffix) > backups or (cutoff is not None and entry.stat(follow_symlinks=False).st_mtime < cutoff)):
                os.unlink(entry.path)
                self._stats["pruned_files"] += 1
    def _write_locked(self, lines: list[bytes]) -> int:
        now_ts, now_day = (t := time.time()), time.strftime("%Y-%m-%d", time.gmtime(t))
        size, payload, max_bytes = self._prepare_day_locked(now_day), b"".join(lines), max(1, self._cfg.max_bytes)
        for chunk in ([payload] if len(payload) <= max_bytes else lines):
            if size > 0 and size + len(chunk) > max_bytes:
                self._rotate_locked()
                size = 0
            with os.fdopen(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as handle:
                os.chmod(self._path, 0o600)
                _ = handle.write(chunk)
            size += len(chunk)
        self._active_day = now_day
        self._stats["written"] += len(lines)
        self._prune_archives_locked(now_ts)
        return len(lines)

class UsageLogSinkAdapter:
    """Адаптер RotatingUsageLogWriter к SinkAdapterProtocol (SinkName.USAGE_JSONL)."""
    def __init__(self, writer: RotatingUsageLogWriter) -> None:
        self._writer: RotatingUsageLogWriter = writer
        self._last_status: str = SinkState.ACTIVE.value if writer.is_enabled() else SinkState.DISABLED.value
    @property
    def sink_name(self) -> SinkName: return SinkName.USAGE_JSONL
    @property
    def state(self) -> SinkState: return SinkState.ACTIVE if self._writer.is_enabled() else SinkState.DISABLED
    @property
    def last_status(self) -> str: return self._last_status if self._writer.is_enabled() else SinkState.DISABLED.value
    def recover_tail_keys(self, limit: int = 100) -> frozenset[str]: return self._writer.recover_tail_keys(limit)
    def write_batch(self, events: Sequence[EventRecordLike]) -> int:
        if not self._writer.is_enabled() or not events:
            self._last_status = SinkState.ACTIVE.value if self._writer.is_enabled() else SinkState.DISABLED.value
            return 0
        before = cast(int, self._writer.status_snapshot()["usage_log_errors"])
        written = self._writer.write_rows([self._with_event_id(ev) for ev in events])
        self._last_status = "error" if cast(int, self._writer.status_snapshot()["usage_log_errors"]) > before else SinkState.ACTIVE.value
        return written
    def status_snapshot(self) -> dict[str, object]:
        return {**self._writer.status_snapshot(), "sink": self.sink_name.value, "last_status": self.last_status}
    @staticmethod
    def _with_event_id(event: EventRecordLike) -> EventRecordLike:
        eid = _resolve_event_id(event, fallback_request_id=True)
        return event if eid is None or event.get("event_id") == eid else {**event, "event_id": eid}

def create_usage_log_writer(cfg: Mapping[str, object] | None = None) -> RotatingUsageLogWriter:
    """Создаёт RotatingUsageLogWriter из явного конфига, env или defaults."""
    opts, en = cfg or {}, (cfg or {}).get("usage_log_enabled")
    def _i(k: str, e: str) -> int: return int(cast(int | str, opts[k] if k in opts else D.get_env_int(e, cast(int, getattr(D, e)))))
    return RotatingUsageLogWriter(UsageLogConfig(
        str(opts.get("usage_log_path", D.get_env_str("BRIDGE_USAGE_LOG_PATH", D.BRIDGE_USAGE_LOG_PATH))),
        _i("usage_log_max_bytes", "BRIDGE_USAGE_LOG_MAX_BYTES"), _i("usage_log_backup_count", "BRIDGE_USAGE_LOG_BACKUP_COUNT"),
        _i("usage_log_retention_days", "BRIDGE_USAGE_LOG_RETENTION_DAYS"),
        bool(opts.get("usage_log_rotate_daily", D.get_env_bool("BRIDGE_USAGE_LOG_ROTATE_DAILY", D.BRIDGE_USAGE_LOG_ROTATE_DAILY))),
        None if en is None else bool(en)))

__all__: tuple[str, ...] = ("USAGE_LOG_FIELDS", "UsageLogConfig", "RotatingUsageLogWriter", "UsageLogSinkAdapter", "row_to_usage_record", "tail_scan_event_ids", "create_usage_log_writer")
