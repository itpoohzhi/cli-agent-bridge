"""Изолированная конвертация PPTX в PDF: `soffice --headless` под macOS `sandbox-exec`."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    AttachmentBlock, AttachmentError, AttachmentSettings, make_attachment_error,
)
from core.attachment_pdf import inspect_pdf_bytes

__all__ = (
    "OfficeConverter", "build_sandbox_profile", "convert_office", "startup_gc",
    "verify_sandbox_self_test",
)

_JOB_PREFIX = "cab-office-"
_INPUT_NAME = "in.pptx"
_OUTPUT_NAME = "in.pdf"
_USERS_ROOT = "/Users"
_SYSTEM_PYTHON = "/usr/bin/python3"
_READABLE_ROOTS = ("/opt/homebrew", "/usr", "/Library", "/System", "/private/var", "/dev")
_PROBE_OK = b"cab-sandbox-ok"
# Запретом считается только EPERM от Seatbelt: ECONNREFUSED, ENOENT и EACCES означают,
# что песочница не сработала. Имена из /Users не печатаются, файлы не открываются.
_PROBE_SOURCE = """
import errno, os, socket, sys
def denied(action):
    try:
        action()
    except OSError as error:
        return error.errno == errno.EPERM
    return False
os.listdir(sys.argv[1])
sock = socket.socket()
sock.settimeout(1.0)
if denied(lambda: sock.connect(("127.0.0.1", 9))) and denied(lambda: os.listdir(sys.argv[2])):
    sys.stdout.write(sys.argv[3])
"""


def _failed(message: str, detail: str = "") -> AttachmentError:
    """Ошибка конвертации с единым кодом 422."""
    return make_attachment_error("office_conversion_failed", message, detail)


def build_sandbox_profile(job_dir: Path) -> str:
    """Строит Seatbelt-профиль; `job_dir` обязан быть каноническим (без симлинков)."""
    escaped = str(job_dir).replace("\\", "\\\\").replace('"', '\\"')
    allowed = "".join(
        f'(allow file-read* (subpath "{root}"))' for root in (escaped, *_READABLE_ROOTS)
    )
    # Побеждает последнее совпавшее правило: allow для `job_dir` идёт после deny /Users.
    return (
        "(version 1)(allow default)(deny network-outbound)"
        f'(deny file-read* (subpath "{_USERS_ROOT}")){allowed}'
        f'(deny file-write* (subpath "{_USERS_ROOT}"))(allow file-write* (subpath "{escaped}"))'
    )


def _job_env(job_dir: Path) -> dict[str, str]:
    """Минимальное окружение: секреты и HOME моста в песочницу не передаются."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(job_dir), "TMPDIR": str(job_dir), "LANG": "en_US.UTF-8",
    }


def _probe_python() -> str:
    """Интерпретатор вне /Users, иначе запрет чтения сломает сам self-test."""
    current = os.path.realpath(sys.executable)
    return _SYSTEM_PYTHON if current.startswith(f"{_USERS_ROOT}/") else current


def verify_sandbox_self_test(settings: AttachmentSettings, job_dir: Path) -> bool:
    """Fail-closed: доказывает запрет сети и чтения /Users до запуска `soffice`."""
    argv = [
        settings.sandbox_exec_binary, "-p", build_sandbox_profile(job_dir),
        _probe_python(), "-I", "-S", "-c", _PROBE_SOURCE,
        str(job_dir), _USERS_ROOT, _PROBE_OK.decode("ascii"),
    ]
    try:
        result = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=job_dir, env=_job_env(job_dir), timeout=settings.office_timeout_s, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise _failed("sandbox self-test failed", type(error).__name__) from error
    if result.returncode != 0 or result.stdout != _PROBE_OK:
        raise _failed("sandbox self-test failed", f"rc={result.returncode}")
    return True


def _is_stale_job(entry: os.DirEntry[str], cutoff: float) -> bool:
    """Настоящий каталог задания (не симлинк) старше порога."""
    if not entry.name.startswith(_JOB_PREFIX):
        return False
    try:
        return entry.is_dir(follow_symlinks=False) and (
            entry.stat(follow_symlinks=False).st_mtime < cutoff
        )
    except OSError:
        return False


def startup_gc(root_dir: Path, max_age_s: float, *, now: float | None = None) -> int:
    """Удаляет брошенные каталоги `cab-office-*`; возвращает число реально удалённых."""
    cutoff = (time.time() if now is None else now) - max_age_s
    try:
        with os.scandir(root_dir) as entries:
            stale = [Path(entry.path) for entry in entries if _is_stale_job(entry, cutoff)]
    except OSError:
        return 0
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)
    return sum(1 for path in stale if not os.path.lexists(path))


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Проверяет выход без сбора: зомби держит PID, и `killpg` не попадёт в чужую группу."""
    try:
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, proc.pid, flags) is not None
    except ChildProcessError:
        return True


def _signal_group(proc: subprocess.Popen[bytes], sig: signal.Signals) -> None:
    """Сигналит группе потомка, пока его лидер ещё не собран."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)


def _stop_group(proc: subprocess.Popen[bytes], settings: AttachmentSettings) -> None:
    """SIGTERM, ожидание grace, SIGKILL остаткам группы и обязательный сбор лидера."""
    try:
        if not _leader_exited(proc):
            _signal_group(proc, signal.SIGTERM)
            deadline = time.monotonic() + settings.stdin_kill_grace_s
            while not _leader_exited(proc) and time.monotonic() < deadline:
                time.sleep(settings.stdin_poll_slice_s)
    finally:
        _signal_group(proc, signal.SIGKILL)
        _ = proc.wait()


def _raise_if_cancelled(cancel: threading.Event) -> None:
    """Обрыв клиента останавливает задание с кодом 499."""
    if cancel.is_set():
        raise make_attachment_error("client_disconnected", "Конвертация отменена клиентом")


def _await_exit(
    proc: subprocess.Popen[bytes], settings: AttachmentSettings, cancel: threading.Event,
) -> None:
    """Ждёт выхода лидера, проверяя отмену и общий дедлайн на каждом срезе."""
    deadline = time.monotonic() + settings.office_timeout_s
    while not _leader_exited(proc):
        _raise_if_cancelled(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _failed("Превышено время конвертации", "timeout")
        _ = cancel.wait(min(settings.stdin_poll_slice_s, remaining))


def _soffice_argv(settings: AttachmentSettings, job_dir: Path) -> list[str]:
    """Команда `soffice` с отдельным профилем пользователя внутри задания."""
    profile_uri = (job_dir / "profile").as_uri()
    return [
        settings.sandbox_exec_binary, "-p", build_sandbox_profile(job_dir),
        settings.office_binary, "--headless", "--norestore", "--invisible",
        f"-env:UserInstallation={profile_uri}", "--convert-to", "pdf",
        "--outdir", str(job_dir / "out"), str(job_dir / _INPUT_NAME),
    ]


def _run_soffice(
    settings: AttachmentSettings, job_dir: Path, cancel: threading.Event,
) -> None:
    """Запускает `soffice` в своей сессии и при любом исходе гасит всю группу."""
    proc = subprocess.Popen(
        _soffice_argv(settings, job_dir), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=job_dir, env=_job_env(job_dir), start_new_session=True,
    )
    try:
        _await_exit(proc, settings, cancel)
    finally:
        _stop_group(proc, settings)
    if proc.returncode != 0:
        raise _failed("soffice завершился с ошибкой", f"rc={proc.returncode}")


def _prepare_job(job_dir: Path, input_bytes: bytes) -> None:
    """Создаёт приватные каталоги 0700 и входной файл 0600."""
    os.chmod(job_dir, 0o700)
    for name in ("profile", "out"):
        (job_dir / name).mkdir(mode=0o700)
    descriptor = os.open(job_dir / _INPUT_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        _ = stream.write(input_bytes)


def _read_output(job_dir: Path, limit: int) -> bytes:
    """Читает PDF без следования симлинкам и не более чем на байт сверх лимита."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(job_dir / "out" / _OUTPUT_NAME, flags)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise _failed("Результат конвертации не является файлом")
        return stream.read(limit + 1)


class OfficeConverter:
    """Владелец активных заданий конвертации и их временных каталогов."""

    def __init__(self) -> None:
        """Создаёт пустой реестр заданий."""
        self._active_jobs: dict[str, Path] = {}
        self._lock: threading.Lock = threading.Lock()

    def _open_job(self) -> tuple[str, Path]:
        """Создаёт каталог задания и сразу берёт его на учёт."""
        # Seatbelt сравнивает реальные пути: /var и /tmp на macOS являются симлинками.
        job_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix=_JOB_PREFIX)))
        with self._lock:
            self._active_jobs[job_dir.name] = job_dir
        return job_dir.name, job_dir

    def cleanup_job(self, job_id: str) -> None:
        """Удаляет каталог задания и снимает его с учёта; повторный вызов безопасен."""
        with self._lock:
            job_dir = self._active_jobs.pop(job_id, None)
        if job_dir is not None:
            shutil.rmtree(job_dir, ignore_errors=True)

    def convert_office(
        self, input_bytes: bytes, mime: str, settings: AttachmentSettings,
        cancel_event: threading.Event | None = None,
    ) -> AttachmentBlock:
        """Возвращает проверенный PDF-блок; исходный PPTX наружу не отдаётся никогда."""
        if mime not in settings.office_enabled_types:
            raise make_attachment_error("office_format_not_enabled", "Формат Office не разрешён")
        if not settings.office_enabled:
            raise make_attachment_error("office_converter_disabled", "Конвертер Office выключен")
        _ = inspect_ooxml_container(input_bytes, mime, settings)
        cancel = cancel_event or threading.Event()
        _raise_if_cancelled(cancel)
        try:
            pdf_bytes = self._convert_in_job(input_bytes, settings, cancel)
        except OSError as error:
            raise _failed("Сбой ввода-вывода конвертера", type(error).__name__) from error
        info = inspect_pdf_bytes(pdf_bytes, settings)
        return AttachmentBlock(
            kind="document", mime="application/pdf", data=pdf_bytes,
            sha256=hashlib.sha256(pdf_bytes).hexdigest(), byte_length=len(pdf_bytes),
            page_count=info.page_count, token_estimate=info.token_estimate,
            origin="converted", origin_sha256=hashlib.sha256(input_bytes).hexdigest(),
        )

    def _convert_in_job(
        self, input_bytes: bytes, settings: AttachmentSettings, cancel: threading.Event,
    ) -> bytes:
        """Проводит задание целиком; каталог удаляется при любом исходе."""
        job_id, job_dir = self._open_job()
        try:
            _prepare_job(job_dir, input_bytes)
            _ = verify_sandbox_self_test(settings, job_dir)
            _run_soffice(settings, job_dir, cancel)
            return _read_output(job_dir, settings.max_document_bytes)
        finally:
            self.cleanup_job(job_id)


def convert_office(
    input_bytes: bytes, mime: str, settings: AttachmentSettings,
    cancel_event: threading.Event | None = None,
) -> AttachmentBlock:
    """Разовая конвертация через собственный `OfficeConverter` без общего состояния."""
    return OfficeConverter().convert_office(input_bytes, mime, settings, cancel_event)
