"""Единый межпроцессно-безопасный JSONL-sink usage-телеметрии прямых терминальных CLI (fail-open).

Opt-in (`BRIDGE_CLI_USAGE_SINK_ENABLED`), строгий allowlist скаляров, потолок строки, защита от симлинков.
Общий постоянный `<target>.lock` (совместим с `cli_usage_sink_local.py`): bounded nonblocking `flock`
(AD-003), открытие/ротация/append целевого файла строго под локом через закреплённый родительский
`dir_fd` + `O_NOFOLLOW` + `fstat` (THREAT-001). Ошибка записи → `False`, вызывающий процесс не падает.
Парсер — compatibility re-export из `core.cli_usage_payload` (AD-004).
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
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final

from core.cli_usage_payload import (  # compatibility re-export (AD-004): один парсер на emitter и runner
    CLI_USAGE_ALLOWLIST as CLI_USAGE_ALLOWLIST,
    parse_cli_usage_payload as parse_cli_usage_payload,
)
from core.log_redaction import redact_log_text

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
    """Убрать управляющие символы, замаскировать секреты и обрезать до `MAX_STR_CHARS`."""
    text = _CONTROL_RE.sub("", value)[: MAX_STR_CHARS * 8]
    return redact_log_text(text)[:MAX_STR_CHARS]


def _clean_scalar(value: Any) -> bool | int | float | str | None:
    """Допустимы только `None|bool|int|float|str`; нефинитные float и прочие типы → None."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _clean_str(value)
    return None


def sanitize_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Оставить только поля allowlist со скалярными значениями (вложенное и чужие ключи отбрасываются)."""
    clean: dict[str, Any] = {}
    for key in CLI_USAGE_ALLOWLIST:
        value = _clean_scalar(record.get(key))
        if value is not None:
            clean[key] = value
    return clean


def _write_all(fd: int, data: bytes) -> None:
    """Одиночная запись с проверкой, что записаны все байты."""
    if os.write(fd, data) != len(data):
        raise OSError("short write")


def _is_under(path: str, directory: str) -> bool:
    """Лежит ли `path` внутри `directory` (оба пути через realpath)."""
    try:
        real_dir = os.path.realpath(directory)
        return os.path.commonpath([os.path.realpath(path), real_dir]) == real_dir
    except (OSError, ValueError):
        return False


def _is_temp_path(path: str) -> bool:
    """Лежит ли путь в системном временном каталоге (`tempfile.gettempdir()` или `/tmp`)."""
    return any(_is_under(path, root) for root in (tempfile.gettempdir(), "/tmp", "/private/tmp"))


def _in_test_context() -> bool:
    """pytest или HOME во временном каталоге: боевая телеметрия запрещена (AD-003)."""
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    home = os.environ.get("HOME", "")
    return bool(home) and _is_temp_path(home)


def _prod_dirs() -> list[str]:
    """Боевые каталоги телеметрии: не-временный HOME и passwd-home (temp-HOME не маскирует настоящий)."""
    homes: set[str] = set()
    expanded = os.path.expanduser("~")
    if expanded and not _is_temp_path(expanded):
        homes.add(expanded)
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            homes.add(pw_dir)
    except (KeyError, OSError):
        pass
    return [os.path.join(h, ".dsh", "telemetry") for h in homes]


def _resolve_target(path: str | None) -> str:
    """Аргумент > env > default; в pytest/temp-HOME default и боевые пути запрещены (AD-003)."""
    explicit = path or os.environ.get(PATH_ENV)
    resolved = os.path.expanduser(explicit or DEFAULT_CLI_USAGE_PATH)
    if not _in_test_context():
        return resolved
    if not explicit or any(_is_under(resolved, d) for d in _prod_dirs()):
        raise ValueError("cli-usage sink: production telemetry path forbidden under pytest/temp-HOME")
    return resolved


def _env_float(name: str, default: float) -> float:
    """Неотрицательный конечный float из env; мусор/отрицательное значение → default."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _acquire_lock(lock_fd: int) -> bool:
    """Bounded nonblocking flock (AD-003): занятость → False, после deadline новых попыток нет.

    Sleep эскалирует от poll/10 до poll/2.5 — плотная сетка передачи лока под конкуренцией
    (замеры: хвостовая сетка 5 мс теряет записи на границе бюджета, 2 мс — без потерь);
    каждый sleep ограничен remaining бюджетом.
    """
    budget = _env_float(LOCK_BUDGET_ENV, DEFAULT_LOCK_BUDGET_S)
    poll = _env_float(LOCK_POLL_ENV, DEFAULT_LOCK_POLL_S) or DEFAULT_LOCK_POLL_S
    deadline = time.monotonic() + budget
    steps = iter((poll / 10, poll / 5, poll / 2.5))
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(next(steps, poll / 2.5), remaining))


def _safe_stat(st: os.stat_result) -> bool:
    """Обычный файл, владелец — текущий euid, без жёстких ссылок (THREAT-001)."""
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1


def _lstat_or_none(dir_fd: int, name: str) -> os.stat_result | None:
    """lstat по basename относительно закреплённого родителя; отсутствие → None."""
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _open_checked(name: str, flags: int, dir_fd: int) -> int:
    """Открытие по basename: O_NOFOLLOW + fstat regular/uid/nlink + mode 0600 (THREAT-001)."""
    try:
        fd = os.open(name, flags | _NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    except FileNotFoundError:
        # macOS: конкурентный O_CREAT соседнего файла кратковременно даёт ENOENT; одна повторная попытка.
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


def _shift_archive(dir_fd: int, name: str, idx: int) -> None:
    """Сдвинуть проверенный архив `.idx` в `.idx+1` (самый старый перезаписывается)."""
    os.rename(f"{name}.{idx}", f"{name}.{idx + 1}", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _rotate_if_needed(dir_fd: int, name: str, incoming: int, max_bytes: int, max_archives: int) -> None:
    """Под локом: сдвинуть цепочку `.N-1 → .N … target → .1` через os.rename(dir_fd) (macOS)."""
    st = _lstat_or_none(dir_fd, name)
    if st is None:
        return
    if not _safe_stat(st):
        raise OSError("unsafe cli-usage target")
    if st.st_size == 0 or st.st_size + incoming <= max_bytes:
        return
    top = 0
    while top < max_archives:
        ast = _lstat_or_none(dir_fd, f"{name}.{top + 1}")
        if ast is None:
            break
        if not _safe_stat(ast):
            raise OSError("unsafe cli-usage archive")
        top += 1
    for idx in range(min(top, max_archives - 1), 0, -1):
        _shift_archive(dir_fd, name, idx)
    os.rename(name, f"{name}.1", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


class CliUsageSink:
    """Конкурентно-безопасный fail-open JSONL-sink: `write(record) -> bool`."""

    def __init__(self, path: str | None = None, config: CliSinkConfig | None = None) -> None:
        """Путь: аргумент > `BRIDGE_CLI_USAGE_LOG_PATH` > default; боевые пути в тестах под guard."""
        cfg = config or CliSinkConfig()
        self._path = _resolve_target(path)
        self._parent = os.path.dirname(self._path)
        self._name = os.path.basename(self._path)
        self._lock_name = self._name + ".lock"
        self._max_bytes = cfg.max_bytes
        self._max_archives = cfg.max_archives
        self._env_flag = cfg.env_flag

    def is_enabled(self) -> bool:
        """Kill-switch: включён только при `1|true|yes|on` (default OFF)."""
        return os.environ.get(self._env_flag, "").strip().lower() in _TRUTHY

    def write(self, record: Mapping[str, Any]) -> bool:
        """Дописать запись; `False` при выключенном флаге, переборе размера, занятом локе или ошибке."""
        if not self.is_enabled():
            return False
        try:
            line = self._encode(record)
            if line is None:
                return False
            self._append(line)
            return True
        except Exception:  # fail-open (THREAT-003): телеметрия не роняет вызывающий процесс
            return False

    @staticmethod
    def _encode(record: Mapping[str, Any]) -> bytes | None:
        """Сериализовать санитизированную запись в UTF-8 строку; `None`, если она длиннее потолка."""
        clean = sanitize_record(record)
        clean.setdefault("ts", datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
        text = json.dumps(clean, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        data = (text + "\n").encode("utf-8")
        return data if len(data) <= MAX_SINK_LINE_BYTES else None

    def _append(self, line: bytes) -> None:
        """Закреплённый родитель dir_fd; общий <target>.lock; open/rotate/write строго под локом."""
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
                os.close(lock_fd)  # закрытие fd освобождает flock; lock-файл никогда не удаляется
        finally:
            os.close(dir_fd)
