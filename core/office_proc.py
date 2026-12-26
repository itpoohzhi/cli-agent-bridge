"""Наблюдение за процессами Office без преждевременного освобождения PID."""
from __future__ import annotations

import io
import os
import re
import select
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import suppress
from typing import BinaryIO


def wrapper_target(stream: BinaryIO) -> bytes | None:
    """Извлекает путь только из единственной команды передачи аргументов."""
    if stream.readline(64).rstrip() != b"#!/bin/sh":
        return None
    cmd = b""
    for line in stream:
        line = line.strip()
        if not line or line.startswith(b"#"):
            continue
        if cmd:
            return None
        cmd = line
    match = re.fullmatch(rb"""(?:exec\s+)?(['"]?)([^'"\r\n]+)\1\s+"\$@"\s*""", cmd)
    return match[2] if match else None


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


def reap_leader(proc: subprocess.Popen[bytes], timeout: float, reserve: float) -> None:
    try:
        proc.wait(timeout=max(0.0, timeout))
    except subprocess.TimeoutExpired:
        kill_group(proc.pid, signal.SIGKILL)
        proc.wait(timeout=reserve)


def abort_command(proc: subprocess.Popen[bytes], poll_slice_s: float, primary: BaseException) -> None:
    if proc.returncode is not None:
        return
    try:
        kill_group(proc.pid, signal.SIGKILL)
    except Exception as err:
        primary.add_note(f"office_cleanup_failed:phase=kill:error={type(err).__name__}")
    try:
        reap_leader(proc, poll_slice_s, poll_slice_s)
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
