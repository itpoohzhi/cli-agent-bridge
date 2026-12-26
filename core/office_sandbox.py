"""Seatbelt, проверка изоляции и общий надзор за процессами Office."""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

from core.attachment_contract import (
    ERR_CLIENT_DISCONNECTED, ERR_OFFICE_FAILED, AttachmentError, AttachmentSettings,
    make_attachment_error,
)

logger = logging.getLogger(__name__)
_READ_ROOTS = (
    "/opt/homebrew", "/usr", "/Library", "/System", "/dev", "/private/etc",
    "/Applications/LibreOffice.app",
)
_PROBE_OK = b"cab-sandbox-ok"
_PROBE_SOURCE = """
import errno, os, socket, sys

def denied(action, cleanup=None):
    try:
        result = action()
    except OSError as error:
        if error.errno == errno.EPERM:
            return
    else:
        if cleanup:
            cleanup(result)
    sys.exit(1)

def check_write(directory):
    path = os.path.join(directory, os.path.basename(sys.argv[1]) + ".write")
    def cleanup(fd):
        os.close(fd)
        os.unlink(path)
    denied(lambda: os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), cleanup)

def check_fork():
    pid = os.fork()
    if pid == 0:
        os._exit(0)

os.listdir(".")
denied(check_fork)
with socket.socket() as sock:
    denied(lambda: sock.connect(("127.0.0.1", 9)))
with socket.socket() as sock:
    denied(lambda: sock.bind(("127.0.0.1", 0)))
    denied(sock.listen)
denied(lambda: os.listdir("/Users"))
denied(lambda: os.open(sys.argv[1], os.O_RDONLY))
for directory in sys.argv[3:]:
    check_write(directory)
sys.stdout.write(sys.argv[2])
"""


def build_sandbox_profile(job_dir: Path) -> str:
    """Только канонический каталог задания доступен на запись, кроме /dev/null."""
    job = str(job_dir).replace("\\", "\\\\").replace('"', '\\"')
    reads = "".join(f'(allow file-read* (subpath "{path}"))' for path in _READ_ROOTS)
    # dyld открывает сам корень для openat.
    return (
        "(version 1)(deny default)(deny network*)(deny network-outbound)(deny network-inbound)"
        "(allow process-exec)(allow signal (target self))(allow sysctl-read)"
        '(allow mach-lookup (global-name "com.apple.coreservices.launchservicesd")'
        ' (global-name "com.apple.windowserver.active"))'
        '(allow file-read* (literal "/"))'
        f'(allow file-read-metadata (path-ancestors "{job}") (literal "/Applications")'
        ' (literal "/var") (literal "/tmp") (literal "/etc"))'
        f'{reads}(deny file-read* (subpath "/Users"))(deny file-write* (subpath "/Users"))'
        f'(allow file-read* (subpath "{job}"))(allow file-write* (subpath "{job}"))'
        '(allow file-write* (literal "/dev/null"))'
        # SingleOfficeIPC: только локальный AF_UNIX в рабочем каталоге, без IP.
        f'(allow network-bind (local unix-socket (subpath "{job}")))'
    )


def job_env(job_dir: Path) -> dict[str, str]:
    """Не передаёт секреты и HOME моста. Относительный путь помещается в sockaddr_un."""
    return {
        "PATH": os.environ.get("PATH", os.defpath), "LANG": "en_US.UTF-8",
        "HOME": str(job_dir), "TMPDIR": str(job_dir), "OSL_SOCKET_PATH": ".",
    }


def failed(message: str, detail: str = "") -> AttachmentError:
    return make_attachment_error(ERR_OFFICE_FAILED, message, detail)


def remaining_time(deadline: float, cancel: threading.Event) -> float:
    if cancel.is_set():
        raise make_attachment_error(ERR_CLIENT_DISCONNECTED, "Конвертация отменена клиентом")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise failed("Превышено время конвертации", "timeout")
    return remaining


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """WNOWAIT удерживает PID лидера до последнего killpg."""
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    try:
        return os.waitid(os.P_PID, proc.pid, flags) is not None
    except ChildProcessError:
        return True


def _process_rows(timeout: float) -> Iterator[tuple[int, int, int, str]]:
    table = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,ppid=,pgid=,lstart="], timeout=timeout, text=True,
    )
    for line in table.splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4 or not all(field.isdecimal() for field in parts[:3]):
            continue
        pid, parent, group = map(int, parts[:3])
        if pid > 0:
            yield pid, parent, group, parts[3].strip()


def _snapshot(root: int, tracked: dict[int, str], timeout: float) -> None:
    """Сохраняет живых потомков даже после setsid и переподчинения launchd."""
    children: dict[int, list[int]] = {}
    live: dict[int, str] = {}
    for pid, parent, group, identity in _process_rows(timeout):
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


def _cleanup_time(end: float) -> float:
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise failed("Превышено время завершения конвертера")
    return remaining


def _matches(pid: int, start: str, end: float) -> bool:
    try:
        actual = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="], text=True, timeout=_cleanup_time(end),
        )
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return actual.strip() == start


def _signal_tree(root: int, tracked: dict[int, str], sig: signal.Signals, end: float | None = None) -> None:
    if end is None:
        end = time.monotonic() + AttachmentSettings().stdin_kill_grace_s
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(root, sig)
    for pid in tracked:
        with suppress(ProcessLookupError, PermissionError):
            if _matches(pid, tracked[pid], end):
                os.kill(pid, sig)


def _terminate(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings, tracked: dict[int, str], end: float,
) -> None:
    """Снимок перед TERM и перед KILL, в том числе после смерти лидера."""
    timeout = max(settings.stdin_kill_grace_s, settings.stdin_poll_slice_s)
    _snapshot(proc.pid, tracked, min(timeout, _cleanup_time(end)))
    if _leader_exited(proc) and not tracked:
        return
    _signal_tree(proc.pid, tracked, signal.SIGTERM, end)
    # Оставляем последний интервал опроса на KILL и сбор процессов.
    term_end = end - settings.stdin_poll_slice_s
    while tracked or not _leader_exited(proc):
        remaining = term_end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(settings.stdin_poll_slice_s, remaining))
        remaining = term_end - time.monotonic()
        if remaining > 0:
            _snapshot(proc.pid, tracked, min(timeout, remaining))


def _wait_gone(tracked: dict[int, str], settings: AttachmentSettings, end: float | None = None) -> None:
    if end is None:
        end = time.monotonic() + settings.stdin_kill_grace_s
    while tracked:
        for pid, start in tracked.copy().items():
            if not _matches(pid, start, end):
                del tracked[pid]
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                del tracked[pid]
            except PermissionError:
                continue
        if tracked:
            time.sleep(min(settings.stdin_poll_slice_s, _cleanup_time(end)))


def _stop_group(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings, tracked: dict[int, str],
) -> None:
    """Держит PID лидера до последнего сигнала и проверяет уход потомков."""
    end = time.monotonic() + settings.stdin_kill_grace_s
    try:
        _terminate(proc, settings, tracked, end)
    finally:
        try:
            _signal_tree(proc.pid, tracked, signal.SIGKILL, end)
        finally:
            proc.wait(timeout=max(0.0, end - time.monotonic()))
            _wait_gone(tracked, settings, end)


def supervise(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings,
    deadline: float, cancel: threading.Event,
) -> None:
    tracked: dict[int, str] = {}
    primary: BaseException | None = None
    try:
        try:
            remaining_time(deadline, cancel)
            while not _leader_exited(proc):
                _snapshot(proc.pid, tracked, remaining_time(deadline, cancel))
                cancel.wait(min(settings.stdin_poll_slice_s, remaining_time(deadline, cancel)))
            remaining_time(deadline, cancel)
        except subprocess.TimeoutExpired as error:
            raise failed("Превышено время конвертации", "timeout") from error
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            _stop_group(proc, settings, tracked)
        except BaseException as cleanup_err:
            if primary is None:
                raise
            note = f"office_cleanup_failed:{type(cleanup_err).__name__}"
            logger.warning("%s", note)
            primary.add_note(note)
    remaining_time(deadline, cancel)


def verify_sandbox_self_test(
    settings: AttachmentSettings, job_dir: Path, *,
    deadline: float | None = None, cancel_event: threading.Event | None = None,
) -> bool:
    """Подтверждает именно EPERM для каждого запрета до обработки входного файла."""
    cancel = cancel_event or threading.Event()
    if deadline is None:
        deadline = time.monotonic() + settings.office_timeout_s
    remaining_time(deadline, cancel)
    try:
        with tempfile.NamedTemporaryFile(dir=job_dir.parent) as sentinel:
            argv = [
                settings.sandbox_exec_binary, "-p", build_sandbox_profile(job_dir),
                "/usr/bin/python3", "-I", "-S", "-c", _PROBE_SOURCE,
                sentinel.name, _PROBE_OK.decode("ascii"), "/private/tmp",
            ]
            if os.access("/opt/homebrew", os.W_OK):
                argv.append("/opt/homebrew")
            proc = subprocess.Popen(
                argv, cwd=job_dir, env=job_env(job_dir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            assert proc.stdout is not None
            with proc.stdout:
                supervise(proc, settings, deadline, cancel)
                os.set_blocking(proc.stdout.fileno(), False)
                if proc.returncode or proc.stdout.read(len(_PROBE_OK) + 1) != _PROBE_OK:
                    raise failed("sandbox self-test failed", f"rc={proc.returncode}")
    except AttachmentError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise failed("sandbox self-test failed", type(error).__name__) from error
    remaining_time(deadline, cancel)
    return True
