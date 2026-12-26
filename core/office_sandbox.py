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
    make_attachment_error, settings_from_mapping,
)
from core.office_proc import (
    abort_command, kill_group, leader_exited as _leader_exited, office_reaper_slot,
    process_rows, read_stdout, reap_leader, update_tree,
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


def run_bounded_command(argv: list[str], deadline: float, cancel: threading.Event, poll_slice_s: float) -> str:
    with office_reaper_slot():
        remaining_time(deadline, cancel)
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            return read_stdout(proc, lambda: remaining_time(deadline, cancel), poll_slice_s)
        except BaseException as error:
            abort_command(proc, poll_slice_s, error)
            raise


def _ps(argv: list[str], end: float, cancel: threading.Event | None, poll: float | None) -> str:
    if cancel is not None:
        interval = poll or settings_from_mapping(environ=os.environ).stdin_poll_slice_s
        return run_bounded_command(argv, end, cancel, interval)
    timeout = end - time.monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return subprocess.check_output(argv, timeout=timeout, text=True)

def _process_rows(
    end: float, cancel: threading.Event | None = None, poll_slice_s: float | None = None,
) -> Iterator[tuple[int, int, int, str]]:
    argv = ["/bin/ps", "-axo", "pid=,ppid=,pgid=,lstart="]
    return process_rows(_ps(argv, end, cancel, poll_slice_s))

def _snapshot(root: int, tracked: dict[int, str], timeout: float = 0.0, *, end: float | None = None) -> None:
    update_tree(root, tracked, _process_rows(time.monotonic() + timeout if end is None else end))

def _matches(pid: int, start: str, end: float, cancel: threading.Event | None = None,
             poll_slice_s: float | None = None) -> bool:
    try:
        row = _ps(["/bin/ps", "-p", str(pid), "-o", "uid=,lstart="], end, cancel, poll_slice_s).split(None, 1)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return len(row) == 2 and row[0] == str(os.geteuid()) and row[1].strip() == start


def _signal_tree(root: int, tracked: dict[int, str], sig: signal.Signals, end: float | None = None) -> None:
    if end is None:
        end = time.monotonic() + settings_from_mapping(environ=os.environ).stdin_kill_grace_s
    kill_group(root, sig)
    for pid, start in tracked.items():
        with suppress(ProcessLookupError, PermissionError):
            if _matches(pid, start, end):
                os.kill(pid, sig)


def _signal(root: int, tracked: dict[int, str] | None, sig: signal.Signals, end: float) -> None:
    if tracked is None:  # Seatbelt запрещает fork; PID лидера удерживается через WNOWAIT.
        kill_group(root, sig)
    else:
        _signal_tree(root, tracked, sig, end)


def _terminate(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings, tracked: dict[int, str] | None, term_end: float,
) -> None:
    if term_end <= time.monotonic() or (_leader_exited(proc) and not tracked):
        return
    _signal(proc.pid, tracked, signal.SIGTERM, term_end)
    while tracked or not _leader_exited(proc):
        remaining = term_end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(settings.stdin_poll_slice_s, remaining))
        if tracked is not None and time.monotonic() < term_end:
            _snapshot(proc.pid, tracked, end=term_end)


def _wait_gone(tracked: dict[int, str], settings: AttachmentSettings, end: float) -> None:
    while tracked:
        for pid, start in tracked.copy().items():
            if not _matches(pid, start, end):
                del tracked[pid]
        if tracked:
            time.sleep(min(settings.stdin_poll_slice_s, max(0.0, end - time.monotonic())))


def _cleanup_error(phase: str, err: Exception) -> AttachmentError:
    return failed("Сбой очистки Office", f"office_cleanup_failed:phase={phase}:error={type(err).__name__}")


def _stop_group(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings, tracked: dict[int, str] | None,
    primary: BaseException | None = None,
) -> None:
    end = time.monotonic() + settings.stdin_kill_grace_s
    kill_reserve = settings.stdin_kill_grace_s / 2.0
    term_end = end - kill_reserve
    phase = "snapshot"
    try:
        if tracked is not None and time.monotonic() < term_end:
            _snapshot(proc.pid, tracked, end=term_end)
        phase = "term"
        _terminate(proc, settings, tracked, term_end)
    except subprocess.TimeoutExpired as err:
        if primary is not None and phase == "snapshot":
            primary.add_note(f"office_cleanup_escalated:phase={phase}:error={type(err).__name__}")
    except Exception as err:
        raise _cleanup_error(phase, err) from err
    finally:
        try:
            phase = "kill"
            _signal(proc.pid, tracked, signal.SIGKILL, end)
        except Exception as err:
            raise _cleanup_error(phase, err) from err
        finally:
            phase = "wait"
            try:
                reap_leader(proc, end)
                phase = "wait_gone"
                if tracked is not None:
                    _wait_gone(tracked, settings, end)
            except Exception as err:
                raise _cleanup_error(phase, err) from err

def supervise(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings,
    deadline: float, cancel: threading.Event, sandboxed: bool = False,
) -> None:
    tracked: dict[int, str] | None = None if sandboxed else {}
    primary: BaseException | None = None
    try:
        remaining_time(deadline, cancel)
        while not _leader_exited(proc):
            if tracked is not None:
                update_tree(proc.pid, tracked, _process_rows(deadline, cancel, settings.stdin_poll_slice_s))
            cancel.wait(min(settings.stdin_poll_slice_s, remaining_time(deadline, cancel)))
        remaining_time(deadline, cancel)
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            _stop_group(proc, settings, tracked, primary)
        except Exception as cleanup_err:
            failure = cleanup_err if isinstance(cleanup_err, AttachmentError) else _cleanup_error("wait", cleanup_err)
            if primary is None:
                raise failure
            note = failure.detail
            logger.warning("%s", note)
            primary.add_note(note)
    remaining_time(deadline, cancel)

def _probe_argv(settings: AttachmentSettings, job_dir: Path, sentinel_name: str) -> list[str]:
    argv = [
        settings.sandbox_exec_binary, "-p", build_sandbox_profile(job_dir), "/usr/bin/python3",
        "-I", "-S", "-c", _PROBE_SOURCE, sentinel_name, _PROBE_OK.decode("ascii"), "/private/tmp",
    ]
    if os.access("/opt/homebrew", os.W_OK):
        argv.append("/opt/homebrew")
    return argv

def verify_sandbox_self_test(settings: AttachmentSettings, job_dir: Path, *,
                             deadline: float | None = None, cancel_event: threading.Event | None = None) -> bool:
    """Подтверждает именно EPERM для каждого запрета до обработки входного файла."""
    cancel = cancel_event or threading.Event()
    if deadline is None:
        deadline = time.monotonic() + settings.office_timeout_s
    remaining_time(deadline, cancel)
    try:
        with office_reaper_slot(), office_reaper_slot(), tempfile.NamedTemporaryFile(dir=job_dir.parent) as sentinel:
            argv = _probe_argv(settings, job_dir, sentinel.name)
            remaining_time(deadline, cancel)
            proc = subprocess.Popen(
                argv, cwd=job_dir, env=job_env(job_dir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            assert proc.stdout is not None
            with proc.stdout:
                if proc.args != argv:
                    supervise(proc, settings, deadline, cancel)
                    raise failed("sandbox self-test failed", "unexpected command")
                supervise(proc, settings, deadline, cancel, sandboxed=True)
                os.set_blocking(proc.stdout.fileno(), False)
                if (proc.returncode, proc.stdout.read(len(_PROBE_OK) + 1)) != (0, _PROBE_OK):
                    raise failed("sandbox self-test failed", f"rc={proc.returncode}")
    except AttachmentError:
        raise
    except RuntimeError as err:
        raise failed("sandbox self-test failed", str(err)) from err
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise failed("sandbox self-test failed", type(error).__name__) from error
    remaining_time(deadline, cancel)
    return True
