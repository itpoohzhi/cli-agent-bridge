"""Универсальный opt-in runner прямых терминальных CLI с fail-open usage-эмиссией (AD-001/002/006).

Effect shell (BND-002): Popen в owned process group, streaming stdout через write-all,
bounded StdoutTail, прозрачные rc/сигналы, одна финальная эмиссия через CliUsageSink.
SIGKILL не перехватывается: эмиссия/cleanup при SIGKILL не гарантированы, нужен внешний
supervisor. Analytics/server/vendor-импорты запрещены границей BND-002.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import time
import uuid
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from core.cli_usage_payload import parse_cli_usage_payload
from core.cli_usage_sink import CliUsageSink

TAIL_ENV: Final[str] = "BRIDGE_CLI_USAGE_TAIL_BYTES"
CHUNK_ENV: Final[str] = "BRIDGE_CLI_USAGE_READ_CHUNK_BYTES"
GRACE_ENV: Final[str] = "BRIDGE_CLI_USAGE_CLEANUP_GRACE_S"
POLL_ENV: Final[str] = "BRIDGE_CLI_USAGE_CLEANUP_POLL_S"
# 65536 — по аналогии с file-tail cap emit_cli_raw_out в cli_usage_sink_local.py (AD-002).
DEFAULT_TAIL_BYTES: Final[int] = 65536
DEFAULT_CHUNK_BYTES: Final[int] = 65536
# 0.2 c — прецедент grace TERM->KILL в core/agy_models_stream_runner.py:_kill_pg.
DEFAULT_GRACE_S: Final[float] = 0.2
# 5 мс — сетка опроса, совместимая с lock poll sink (AD-003).
DEFAULT_POLL_S: Final[float] = 0.005
_FORWARDED: Final[tuple[int, ...]] = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
_HAS_WAITID: Final[bool] = hasattr(os, "waitid") and hasattr(os, "WNOWAIT")
_SUFFIXES: Final[tuple[str, ...]] = (".sh", ".exe", ".bat", ".cmd", ".py")


@dataclass(frozen=True)
class RunMeta:
    """Метаданные хода для allowlist-записи (явные поля приоритетнее payload)."""

    model: str | None = None
    backend_id: str | None = None
    route: str = "cli-direct"
    transport_kind: str = "cli-direct"
    subagent_id: str | None = None
    subagent_role: str | None = None
    request_id: str | None = None
    log_path: str | None = None


class StdoutTail:
    """Bounded tail stdout (AD-002): deque[bytes] <= cap, вытеснение oldest, копия-снимок."""

    def __init__(self, cap: int) -> None:
        self._cap = max(cap, 1)
        self._chunks: deque[bytes] = deque()
        self._size = 0
        self._truncated = False

    def feed(self, chunk: bytes) -> None:
        """Chunk >= cap целиком уходит наружу, но в tail остаются только его последние cap bytes."""
        if len(chunk) >= self._cap:
            self._truncated = self._truncated or len(chunk) > self._cap or self._size > 0
            self._chunks = deque((chunk[-self._cap:],))
            self._size = self._cap
            return
        self._chunks.append(chunk)
        self._size += len(chunk)
        while self._size > self._cap:
            self._truncated = True
            oldest = self._chunks[0]
            excess = self._size - self._cap
            if len(oldest) <= excess:
                self._chunks.popleft()
                self._size -= len(oldest)
            else:
                self._chunks[0] = oldest[excess:]
                self._size = self._cap

    def decode_tail(self) -> str:
        """При вытеснении первая неполная строка отбрасывается до первого \\n; без \\n -> ""."""
        data = b"".join(self._chunks)
        if self._truncated:
            cut = data.find(b"\n")
            if cut < 0:
                return ""
            data = data[cut + 1:]
        return data.decode("utf-8", errors="replace")


def _env_int(name: str, default: int) -> int:
    """Положительный int из env; мусор или <= 0 -> default."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _env_float(name: str, default: float) -> float:
    """Конечный неотрицательный float из env; мусор -> default."""
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _write_all(fd: int, data: bytes) -> None:
    """Write-all через memoryview: short write дозаписывается, EINTR повторяется, zero write -> OSError."""
    view = memoryview(data)
    while len(view):
        try:
            written = os.write(fd, view)
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError("cli-usage runner: zero write on stdout")
        view = view[written:]


def _drain(fd: int, out_fd: int, tail: StdoutTail, chunk_bytes: int) -> None:
    """Читать stdout чанками, немедленно передавать наружу и кормить bounded tail."""
    forwarding = True
    while True:
        try:
            chunk = os.read(fd, chunk_bytes)
        except InterruptedError:
            continue
        if not chunk:
            return
        if forwarding:
            try:
                _write_all(out_fd, chunk)
            except OSError:
                forwarding = False  # потребитель закрыл stdout: дочитываем ради tail/хода
        tail.feed(chunk)


def _killpg_safe(pgid: int, sig: int) -> None:
    """Сигнал owned группе; уже мёртвая группа — не ошибка."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _leader_exited(pid: int) -> bool:
    """waitid(WNOWAIT|WNOHANG): статус без reap; нет waitid на платформе -> False."""
    if not _HAS_WAITID:
        return False
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _wait_leader(pid: int, grace: float, poll: float) -> bool:
    """Ждать выхода leader до deadline без reap (PID/PGID не переиспользуется)."""
    deadline = time.monotonic() + grace
    while not _leader_exited(pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll, remaining))
    return True


def _finalize(child: subprocess.Popen[bytes], grace: float, poll: float) -> int:
    """Leader unreaped до group cleanup; затем TERM/KILL sweep descendants и final wait."""
    pid = child.pid
    if not _wait_leader(pid, grace, poll):
        _killpg_safe(pid, signal.SIGTERM)
        if not _wait_leader(pid, grace, poll):
            _killpg_safe(pid, signal.SIGKILL)
            _wait_leader(pid, grace, poll)
    _killpg_safe(pid, signal.SIGTERM)
    time.sleep(grace)
    _killpg_safe(pid, signal.SIGKILL)
    return child.wait()


def _install_forwarders(holder: list[int]) -> list[tuple[int, Any]]:
    """Пересылать catchable сигналы owned группе; до spawn holder пуст."""
    def forward(sig: int, _frame: Any) -> None:
        if holder:
            _killpg_safe(holder[0], sig)
    return [(sig, signal.signal(sig, forward)) for sig in _FORWARDED]


def _restore_forwarders(saved: Sequence[tuple[int, Any]]) -> None:
    for sig, handler in saved:
        signal.signal(sig, handler)


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def _spawn(command: Sequence[str]) -> subprocess.Popen[bytes]:
    """Новая сессия без controlling terminal (no SIGTTIN/SIGTTOU); TTY stdin -> DEVNULL (AD-006)."""
    stdin = subprocess.DEVNULL if _stdin_is_tty() else None
    return subprocess.Popen(list(command), stdin=stdin, stdout=subprocess.PIPE,
                            bufsize=0, start_new_session=True)


def infer_backend(command: Sequence[str]) -> str:
    """backend_id по basename бинаря без скриптового расширения (без vendor-хардкода)."""
    name = os.path.basename(command[0])
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[:-len(suffix)] or "cli-direct"
    return name or "cli-direct"


def _build_record(meta: RunMeta, usage: dict[str, Any] | None, elapsed_ms: float,
                  reason: str | None) -> dict[str, Any]:
    """Слить usage с метаданными хода; без usage -> usage_present=false + reason."""
    record: dict[str, Any] = dict(usage) if usage is not None else {
        "usage_present": False, "usage_missing_reason": reason or "no_usage_in_tail"}
    fields = {
        "request_id": meta.request_id or uuid.uuid4().hex,
        "model": meta.model, "backend_id": meta.backend_id, "route": meta.route,
        "transport_kind": meta.transport_kind, "subagent_id": meta.subagent_id,
        "subagent_role": meta.subagent_role, "elapsed_ms": round(elapsed_ms, 3),
    }
    record.update({k: v for k, v in fields.items() if v is not None})
    return record


def _emit(meta: RunMeta, tail: StdoutTail | None, elapsed_ms: float, reason: str | None) -> None:
    """Одна fail-open эмиссия после хода; выключенный sink -> без parser/uuid/FS write (AD-006)."""
    try:
        sink = CliUsageSink(meta.log_path)
        if not sink.is_enabled():
            return
        usage = parse_cli_usage_payload(tail.decode_tail()) if tail is not None else None
        sink.write(_build_record(meta, usage, elapsed_ms, reason))
    except Exception:  # fail-open: телеметрия не меняет исход CLI
        pass


def _self_signal(sig: int) -> None:
    """Воспроизвести signal death ребёнка после эмиссии/reap (restore-default + self-signal)."""
    signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)


def run(command: Sequence[str], meta: RunMeta) -> int:
    """Прогнать команду, стримить stdout, сохранить rc/сигналы и один раз эмитить usage."""
    if not command:
        raise ValueError("cli-usage runner: empty command")
    if meta.backend_id is None:
        meta = replace(meta, backend_id=infer_backend(command))
    started = time.monotonic()
    holder: list[int] = []
    saved = _install_forwarders(holder)
    tail = StdoutTail(_env_int(TAIL_ENV, DEFAULT_TAIL_BYTES))
    grace = _env_float(GRACE_ENV, DEFAULT_GRACE_S)
    poll = _env_float(POLL_ENV, DEFAULT_POLL_S) or DEFAULT_POLL_S
    try:
        try:
            child = _spawn(command)
        except OSError:
            _emit(meta, None, 0.0, "spawn_error")
            return 127
        holder.append(child.pid)
        try:
            _drain(child.stdout.fileno(), sys.stdout.fileno(), tail,
                   _env_int(CHUNK_ENV, DEFAULT_CHUNK_BYTES))
            rc = _finalize(child, grace, poll)
        except BaseException:
            _killpg_safe(child.pid, signal.SIGKILL)
            child.wait()
            raise
        finally:
            child.stdout.close()
        _emit(meta, tail, (time.monotonic() - started) * 1000.0, None)
        if rc < 0:
            _self_signal(-rc)
        return rc
    finally:
        _restore_forwarders(saved)
