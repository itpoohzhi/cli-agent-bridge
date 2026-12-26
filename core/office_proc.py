"""Наблюдение за процессами Office без преждевременного освобождения PID."""
from __future__ import annotations

import io
import os
import re
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import BinaryIO
from weakref import WeakSet

_deferred: WeakSet[subprocess.Popen[bytes]] = WeakSet()
_defer_lock = threading.Lock()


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


def _reap_deferred(proc: subprocess.Popen[bytes]) -> None:
    with suppress(OSError):
        kill_group(proc.pid, signal.SIGKILL)
    with suppress(subprocess.SubprocessError):
        proc.wait()


def defer_reap(proc: subprocess.Popen[bytes]) -> None:
    """Отдельный поток на зависшего лидера, чтобы не задерживать остальных."""
    with _defer_lock:
        if proc in _deferred:
            return
        threading.Thread(target=_reap_deferred, args=(proc,), daemon=True).start()
        _deferred.add(proc)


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
