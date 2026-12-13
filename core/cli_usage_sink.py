"""Межпроцессно-безопасный JSONL-sink usage-телеметрии прямых CLI (fail-open + SinkAdapterProtocol).

Opt-in (`BRIDGE_CLI_USAGE_SINK_ENABLED`), строгий allowlist, `<target>.lock` + bounded nonblocking `flock`,
закреплённый `dir_fd` + `O_NOFOLLOW` + `fstat` (THREAT-001/003). Парсер — re-export из `core.cli_usage_payload`.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import pwd
import re
import stat
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from core.cli_usage_payload import (  # compatibility re-export (AD-004)
    CLI_USAGE_ALLOWLIST as CLI_USAGE_ALLOWLIST,
    parse_cli_usage_payload as parse_cli_usage_payload,
)
from core.log_redaction import redact_log_text
from core.telemetry_contracts import EventRecordLike, SinkName, SinkState
from core.usage_log import tail_scan_event_ids

DEFAULT_CLI_USAGE_PATH: Final[str] = os.path.expanduser("~/.dsh/telemetry/cli-usage.jsonl")
PATH_ENV: Final[str] = "BRIDGE_CLI_USAGE_LOG_PATH"
ENABLED_ENV: Final[str] = "BRIDGE_CLI_USAGE_SINK_ENABLED"
LOCK_BUDGET_ENV: Final[str] = "BRIDGE_CLI_USAGE_LOCK_BUDGET_S"
LOCK_POLL_ENV: Final[str] = "BRIDGE_CLI_USAGE_LOCK_POLL_S"
MAX_SINK_LINE_BYTES: Final[int] = 4096
MAX_STR_CHARS: Final[int] = 256
DEFAULT_LOCK_BUDGET_S: Final[float] = 0.025
DEFAULT_LOCK_POLL_S: Final[float] = 0.005
_TRUTHY: Final[frozenset[str]] = frozenset(("1", "true", "yes", "on"))
_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY: Final[int] = getattr(os, "O_DIRECTORY", 0)
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@dataclass(frozen=True)
class CliSinkConfig:
    """Параметры ротации и имя env-флага kill-switch."""
    max_bytes: int = 10 * 1024 * 1024
    max_archives: int = 10
    env_flag: str = ENABLED_ENV


def _clean_str(value: str) -> str:
    return redact_log_text(_CONTROL_RE.sub("", value)[: MAX_STR_CHARS * 8])[:MAX_STR_CHARS]

def _clean_scalar(value: Any) -> bool | int | float | str | None:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _clean_str(value) if isinstance(value, str) else None

def sanitize_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Оставить только поля allowlist со скалярными значениями (вложенное и чужие ключи отбрасываются)."""
    clean: dict[str, Any] = {}
    for key in CLI_USAGE_ALLOWLIST:
        if (value := _clean_scalar(record.get(key))) is not None:
            clean[key] = value
    return clean

def _write_all(fd: int, data: bytes) -> None:
    if os.write(fd, data) != len(data):
        raise OSError("short write")

def _is_under(path: str, directory: str) -> bool:
    try:
        real_dir = os.path.realpath(directory)
        return os.path.commonpath([os.path.realpath(path), real_dir]) == real_dir
    except (OSError, ValueError):
        return False

def _is_temp_path(path: str) -> bool:
    return any(_is_under(path, root) for root in (tempfile.gettempdir(), "/tmp", "/private/tmp"))

def _in_test_context() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    home = os.environ.get("HOME", "")
    return bool(home) and _is_temp_path(home)

def _prod_dirs() -> list[str]:
    homes: set[str] = set()
    expanded = os.path.expanduser("~")
    if expanded and not _is_temp_path(expanded):
        homes.add(expanded)
    try:
        if pw_dir := pwd.getpwuid(os.getuid()).pw_dir:
            homes.add(pw_dir)
    except (KeyError, OSError):
        pass
    return [os.path.join(h, ".dsh", "telemetry") for h in homes]

def _resolve_target(path: str | None) -> str:
    explicit = path or os.environ.get(PATH_ENV)
    resolved = os.path.expanduser(explicit or DEFAULT_CLI_USAGE_PATH)
    if not _in_test_context():
        return resolved
    if not explicit or any(_is_under(resolved, d) for d in _prod_dirs()):
        raise ValueError("cli-usage sink: production telemetry path forbidden under pytest/temp-HOME")
    return resolved

def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default

def _acquire_lock(lock_fd: int) -> bool:
    """Bounded nonblocking flock (AD-003): занятость → False, после deadline новых попыток нет."""
    budget = _env_float(LOCK_BUDGET_ENV, DEFAULT_LOCK_BUDGET_S)
    poll = _env_float(LOCK_POLL_ENV, DEFAULT_LOCK_POLL_S) or DEFAULT_LOCK_POLL_S
    deadline, steps = time.monotonic() + budget, iter((poll / 10, poll / 5, poll / 2.5))
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        if (remaining := deadline - time.monotonic()) <= 0:
            return False
        time.sleep(min(next(steps, poll / 2.5), remaining))

def _safe_stat(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1

def _lstat_or_none(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None

def _open_checked(name: str, flags: int, dir_fd: int) -> int:
    """Открытие по basename: O_NOFOLLOW + fstat regular/uid/nlink + mode 0600 (THREAT-001)."""
    try:
        fd = os.open(name, flags | _NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    except FileNotFoundError:
        fd = os.open(name, flags | _NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not _safe_stat(st):
            raise OSError("unsafe cli-usage file")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd

def _rotate_if_needed(dir_fd: int, name: str, incoming: int, max_bytes: int, max_archives: int) -> None:
    """Под локом: сдвинуть цепочку `.N-1 → .N … target → .1` через os.rename(dir_fd)."""
    st = _lstat_or_none(dir_fd, name)
    if st is None:
        return
    if not _safe_stat(st):
        raise OSError("unsafe cli-usage target")
    if st.st_size == 0 or st.st_size + incoming <= max_bytes:
        return
    top = 0
    while top < max_archives and (ast := _lstat_or_none(dir_fd, f"{name}.{top + 1}")) is not None:
        if not _safe_stat(ast):
            raise OSError("unsafe cli-usage archive")
        top += 1
    for idx in range(min(top, max_archives - 1), 0, -1):
        os.rename(f"{name}.{idx}", f"{name}.{idx + 1}", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    os.rename(name, f"{name}.1", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


class CliUsageSink:
    """Конкурентно-безопасный fail-open JSONL-sink: `write(record) -> bool` и `write_status(record) -> str`."""

    def __init__(self, path: str | None = None, config: CliSinkConfig | None = None) -> None:
        cfg = config or CliSinkConfig()
        self._path = _resolve_target(path)
        self._parent, self._name = os.path.dirname(self._path), os.path.basename(self._path)
        self._lock_name = self._name + ".lock"
        self._max_bytes, self._max_archives, self._env_flag = cfg.max_bytes, cfg.max_archives, cfg.env_flag

    def is_enabled(self) -> bool:
        return os.environ.get(self._env_flag, "").strip().lower() in _TRUTHY

    def write_status(self, record: Mapping[str, Any]) -> str:
        """Дописать запись с явным статусом: `disabled` | `written` | `overflow_or_error` (fail-open)."""
        if not self.is_enabled():
            return "disabled"
        try:
            if (line := self._encode(record)) is None:
                return "overflow_or_error"
            self._append(line)
            return "written"
        except Exception:  # fail-open (THREAT-003): телеметрия не роняет вызывающий процесс
            return "overflow_or_error"

    def write(self, record: Mapping[str, Any]) -> bool:
        """Дописать запись; `False` при выключенном флаге, переборе размера, занятом локе или ошибке."""
        return self.write_status(record) == "written"

    def recover_tail_keys(self, limit: int = 100) -> frozenset[str]:
        """Ограниченный tail-scan последних <= limit ключей активного файла (O_NOFOLLOW + fstat)."""
        return tail_scan_event_ids(self._path, limit)

    @staticmethod
    def _encode(record: Mapping[str, Any]) -> bytes | None:
        clean = sanitize_record(record)
        clean.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
        data = (json.dumps(clean, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        return data if len(data) <= MAX_SINK_LINE_BYTES else None

    def _append(self, line: bytes) -> None:
        if self._parent:
            os.makedirs(self._parent, mode=0o700, exist_ok=True)
        dir_fd = os.open(self._parent or ".", os.O_RDONLY | _O_DIRECTORY | _NOFOLLOW)
        try:
            lock_fd = _open_checked(self._lock_name, os.O_RDWR | os.O_CREAT, dir_fd)
            try:
                if not _acquire_lock(lock_fd):
                    raise OSError("cli-usage lock busy")
                _rotate_if_needed(dir_fd, self._name, len(line), self._max_bytes, self._max_archives)
                fd = _open_checked(self._name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, dir_fd)
                try:
                    _write_all(fd, line)
                finally:
                    os.close(fd)
            finally:
                os.close(lock_fd)
        finally:
            os.close(dir_fd)


class CliUsageSinkAdapter:
    """Адаптер CliUsageSink к SinkAdapterProtocol с явным статусом для fanout."""
    def __init__(self, sink: CliUsageSink) -> None:
        self._sink, self._written, self._errors = sink, 0, 0
        self._last_status: str = "written" if sink.is_enabled() else "disabled"
    @property
    def sink_name(self) -> SinkName: return SinkName.CLI_USAGE_JSONL
    @property
    def last_status(self) -> str: return self._last_status if self._sink.is_enabled() else "disabled"
    @property
    def state(self) -> SinkState:
        if not self._sink.is_enabled():
            return SinkState.DISABLED
        return SinkState.DEGRADED_OVERFLOW if self._last_status == "overflow_or_error" else SinkState.ACTIVE
    def write_batch_with_status(self, events: Sequence[EventRecordLike]) -> tuple[int, str]:
        if not self._sink.is_enabled():
            self._last_status = "disabled"
            return 0, "disabled"
        written, had_error = 0, False
        for event in events:
            st = self._sink.write_status(self._prepare(event))
            if st == "written":
                written += 1
                self._written += 1
            elif st == "disabled":
                self._last_status = "disabled"
                return written, "disabled"
            else:
                had_error, self._errors = True, self._errors + 1
        self._last_status = "overflow_or_error" if had_error else "written"
        return written, self._last_status
    def write_batch(self, events: Sequence[EventRecordLike]) -> int: return self.write_batch_with_status(events)[0]
    def recover_tail_keys(self, limit: int = 100) -> frozenset[str]: return self._sink.recover_tail_keys(limit)
    def status_snapshot(self) -> dict[str, Any]:
        return {"sink": self.sink_name.value, "enabled": self._sink.is_enabled(), "state": self.state.value, "status": self.last_status, "written": self._written, "errors": self._errors}
    @staticmethod
    def _prepare(event: EventRecordLike) -> Mapping[str, Any]:
        if not isinstance(event, Mapping) or (isinstance(event.get("request_id"), str) and event.get("request_id")):
            return event
        for key in ("event_id", "_spool_id"):
            if isinstance(val := event.get(key), str) and val:
                return {**event, "request_id": val}
        return event
