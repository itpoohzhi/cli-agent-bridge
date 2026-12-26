"""Наблюдение за процессами Office без преждевременного освобождения PID."""
from __future__ import annotations

import io
import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import BinaryIO

from core.pgid_reaper import DEFAULT_REAPER_BOUND
from core.proc_groups import _env_seconds
from core.runtime_env import positive_int

logger = logging.getLogger(__name__)
_deferred: list[subprocess.Popen[bytes]] = []
_defer_lock = threading.Lock()
_reserved: int = 0
_slot = threading.local()
_reaper_wake = threading.Event()
_reaper_thread: threading.Thread | None = None


def wrapper_target(stream: BinaryIO) -> bytes | None:
    """Извлекает путь только из единственной команды передачи аргументов."""
    if stream.readline() not in (b"#!/bin/sh\n", b"#!/bin/sh\r\n"):
        return None
    cmd = b""
    for line in stream:
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        if cmd:
            return None
        cmd = line
    match = re.fullmatch(
        rb"(?:exec[ \t]+)?(?:'(/[^'\r\n\x00]+)'"
        rb'|"(/[^$`\\"\r\n\x00]+)"'
        rb"""|(/[^\s'"\\$`;&|<>()*?\[\]#~\x00]+))"""
        rb'[ \t]+"\$@"',
        cmd,
    )
    return (match[1] or match[2] or match[3]) if match else None


def read_stdout(proc: subprocess.Popen[bytes], remaining: Callable[[], float], poll_slice_s: float) -> str:
    """Читаем до EOF до вызова poll(), чтобы при отмене ещё владеть PGID."""
    assert proc.stdout is not None
    data = bytearray()
    with proc.stdout as stream:
        os.set_blocking(stream.fileno(), False)
        while True:
            if not select.select([stream], [], [], min(poll_slice_s, remaining()))[0]:
                continue
            part = os.read(stream.fileno(), io.DEFAULT_BUFFER_SIZE)
            if not part:
                break
            data.extend(part)
    while proc.poll() is None:
        try:
            proc.wait(timeout=min(poll_slice_s, remaining()))
        except subprocess.TimeoutExpired:
            continue
    remaining()
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, proc.args)
    return os.fsdecode(bytes(data))


def kill_group(pid: int, sig: signal.Signals) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


def _drain_deferred_locked() -> None:
    for proc in _deferred.copy():
        with suppress(OSError, subprocess.SubprocessError):
            if proc.poll() is not None:
                _deferred.remove(proc)


def _run_reaper() -> None:
    global _reaper_thread
    interval = _env_seconds("BRIDGE_KILL_POLL_INTERVAL_S", 0.05, 0.005)
    while True:
        with _defer_lock:
            _reaper_wake.clear()
            # Не даём параллельному poll() освободить PID между проверкой и killpg.
            for proc in _deferred:
                if proc.returncode is None:
                    with suppress(OSError):
                        kill_group(proc.pid, signal.SIGKILL)
            _drain_deferred_locked()
            if not _deferred and _reserved == 0:
                # Новая запись после этой проверки должна запустить свой поток.
                _reaper_thread = None
                return
        _reaper_wake.wait(timeout=min(interval, threading.TIMEOUT_MAX))


def _ensure_reaper_locked() -> None:
    global _reaper_thread
    if _reaper_thread is None or not _reaper_thread.is_alive():
        try:
            _reaper_thread = threading.Thread(target=_run_reaper, args=(), daemon=True)
            _reaper_thread.start()
        except RuntimeError as err:
            _reaper_thread = None
            raise RuntimeError("office_deferred_reaper_start_failed") from err


def _slot_frames() -> list[bool]:
    frames: list[bool] | None = getattr(_slot, "frames", None)
    if frames is None:
        frames = _slot.frames = []
    return frames


@contextmanager
def office_reaper_slot() -> Iterator[None]:
    """Резервируем место и запускаем поток до появления дочернего процесса."""
    global _reserved
    frames = _slot_frames()
    with _defer_lock:
        _drain_deferred_locked()
        limit = positive_int(os.environ, "BRIDGE_OFFICE_REAPER_MAX_PENDING", DEFAULT_REAPER_BOUND)
        if len(_deferred) + _reserved >= limit:
            raise RuntimeError("office_deferred_reaper_queue_full")
        _ensure_reaper_locked()
        _reserved += 1
        frames.append(True)
    try:
        yield
    finally:
        with _defer_lock:
            if frames.pop():
                _reserved -= 1
            _reaper_wake.set()


def _enqueue_locked(proc: subprocess.Popen[bytes]) -> None:
    """Атомарно передаём в очередь только резерв текущего процесса."""
    global _reserved
    if proc in _deferred:
        return
    frames = _slot_frames()
    if frames and frames[-1]:
        frames[-1] = False
        _reserved -= 1
    else:
        limit = positive_int(os.environ, "BRIDGE_OFFICE_REAPER_MAX_PENDING", DEFAULT_REAPER_BOUND)
        if len(_deferred) + _reserved >= limit:
            logger.warning("office_deferred_reaper_queue_full")
            return
    _deferred.append(proc)


def defer_reap(proc: subprocess.Popen[bytes]) -> None:
    """Сигнал предшествует любому отказу очереди или запуска потока."""
    if proc.returncode is None:
        with suppress(OSError):
            kill_group(proc.pid, signal.SIGKILL)
    with suppress(OSError, subprocess.SubprocessError):
        if proc.poll() is not None:
            return
    with _defer_lock:
        _enqueue_locked(proc)
        _reaper_wake.set()
        try:
            _ensure_reaper_locked()
        except RuntimeError:
            logger.warning("office_deferred_reaper_start_failed")


def reap_leader(proc: subprocess.Popen[bytes], end: float) -> None:
    try:
        proc.wait(timeout=max(0.0, end - time.monotonic()))
    except subprocess.TimeoutExpired:
        defer_reap(proc)
        raise


def abort_command(proc: subprocess.Popen[bytes], poll_slice_s: float, primary: BaseException) -> None:
    end = time.monotonic() + poll_slice_s
    if proc.returncode is not None:
        return
    try:
        kill_group(proc.pid, signal.SIGKILL)
    except Exception as err:
        primary.add_note(f"office_cleanup_failed:phase=kill:error={type(err).__name__}")
    try:
        reap_leader(proc, end)
    except Exception as err:
        primary.add_note(f"office_cleanup_failed:phase=wait:error={type(err).__name__}")


def leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """WNOWAIT удерживает PID лидера до последнего killpg."""
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    try:
        return os.waitid(os.P_PID, proc.pid, flags) is not None
    except ChildProcessError:
        return True


def process_rows(table: str) -> Iterator[tuple[int, int, int, str]]:
    for line in table.splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4 or not all(field.isdecimal() for field in parts[:3]):
            continue
        pid, parent, group = map(int, parts[:3])
        if pid > 0:
            yield pid, parent, group, parts[3].strip()


def update_tree(root: int, tracked: dict[int, str], rows: Iterator[tuple[int, int, int, str]]) -> None:
    """Сохраняет живых потомков даже после setsid и переподчинения launchd."""
    children: dict[int, list[int]] = {}
    live: dict[int, str] = {}
    for pid, parent, group, identity in rows:
        if pid == root or tracked.get(pid, identity) != identity:
            continue
        live[pid] = identity
        children.setdefault(root if group == root else parent, []).append(pid)
    for pid, start in tracked.copy().items():
        if live.get(pid) != start:
            del tracked[pid]
    pending = [root, *tracked]
    while pending:
        for pid in children.get(pending.pop(), ()):
            if pid not in tracked:
                tracked[pid] = live[pid]
                pending.append(pid)
