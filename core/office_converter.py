"""Изолированная конвертация PPTX в PDF: `soffice --headless` под macOS `sandbox-exec`."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from core.attachment_container import inspect_ooxml_container
from core.attachment_contract import (
    ERR_OFFICE_DISABLED, ERR_OFFICE_FORMAT, KIND_DOCUMENT, ORIGIN_CONVERTED, PDF_MIME,
    AttachmentBlock, AttachmentError, AttachmentSettings, make_attachment_error, settings_from_mapping,
)
from core.attachment_pdf import inspect_pdf_bytes
from core.office_proc import office_reaper_slot, wrapper_target
from core.office_sandbox import (
    build_sandbox_profile, failed, job_env, remaining_time, run_bounded_command, supervise, verify_sandbox_self_test,
)

__all__ = ("OfficeConverter", "build_sandbox_profile", "convert_office", "startup_gc", "verify_sandbox_self_test")

_JOB_PREFIX = "cab-office-"
_INPUT_NAME = "in.pptx"
_OUTPUT_NAME = "in.pdf"
_Identity = tuple[int, int]
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_BOOT_ID_CACHE: str | None = None


def _boot_id(
    timeout_s: float | None = None, cancel: threading.Event | None = None,
    deadline: float | None = None, settings: AttachmentSettings | None = None,
) -> str:
    """Числовая часть kern.boottime не зависит от часового пояса."""
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE is not None:
        return _BOOT_ID_CACHE
    settings = settings or settings_from_mapping(environ=os.environ)
    if deadline is None:
        deadline = time.monotonic() + (settings.office_timeout_s if timeout_s is None else timeout_s)
    try:
        value = run_bounded_command(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"], deadline,
            cancel or threading.Event(), settings.stdin_poll_slice_s,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    timestamp, brace, _ = value.partition("}")
    boot = (timestamp + brace).strip() or "unknown"
    if boot != "unknown":
        _BOOT_ID_CACHE = boot  # pyright: ignore[reportConstantRedefinition]
    return boot


def _identity(info: os.stat_result) -> _Identity:
    return info.st_dev, info.st_ino


@contextmanager
def _directory(path: Path | str, expected: _Identity, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, _DIR_FLAGS, dir_fd=parent)
    try:
        if _identity(os.fstat(fd)) != expected:
            raise failed("Каталог конвертации подменён")
        yield fd
    finally:
        os.close(fd)


def _previous_boot(directory: int, marker: str, current: str) -> bool:
    if current in ("", "unknown") or Path(marker).name != marker:
        return False
    try:
        fd = os.open(marker, _FILE_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        expected = current.encode()
        saved = os.read(fd, max(len(expected), len(b"unknown")) + 1).strip()
        return saved not in (b"", b"unknown", expected)
    finally:
        os.close(fd)


def _is_stale_job(entry: os.DirEntry[str], cutoff: float, marker: str, boot_id: str) -> bool:
    if not entry.name.startswith(_JOB_PREFIX):
        return False
    try:
        info = entry.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            return False
        with _directory(entry.path, _identity(info)) as fd:
            return info.st_mtime < cutoff or _previous_boot(fd, marker, boot_id)
    except (OSError, AttachmentError):
        return False


def startup_gc(
    root_dir: Path, max_age_s: float, *, now: float | None = None, boot_id: str | None = None,
) -> int:
    """Старые загрузки удаляем сразу. Для mtime на диске нужны календарные часы."""
    cutoff = (time.time() if now is None else now) - max_age_s
    settings = settings_from_mapping(environ=os.environ)
    current = _boot_id(settings.office_timeout_s) if boot_id is None else boot_id
    try:
        with os.scandir(root_dir) as entries:
            stale = [Path(e.path) for e in entries if _is_stale_job(e, cutoff, settings.office_boot_marker, current)]
    except OSError:
        return 0
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)
    return sum(1 for path in stale if not os.path.lexists(path))


def _resolve_office_binary(binary: str) -> str:
    """Обходит только обёртку LibreOffice, которой потребовался бы fork."""
    found = shutil.which(binary)
    if not found or not Path(found).is_file():
        return binary
    with suppress(OSError, ValueError), open(found, "rb") as stream:
        if raw := wrapper_target(stream):
            target = os.fsdecode(raw)
            if Path(target).is_file() and os.access(target, os.X_OK):
                return target
    return binary


def _soffice_argv(settings: AttachmentSettings, job_dir: Path) -> list[str]:
    """Команда `soffice` с отдельным профилем пользователя внутри задания."""
    profile_uri = (job_dir / "profile").as_uri()
    return [
        settings.sandbox_exec_binary, "-p", build_sandbox_profile(job_dir),
        _resolve_office_binary(settings.office_binary), "--headless", "--norestore", "--invisible",
        f"-env:UserInstallation={profile_uri}", "--convert-to", "pdf",
        "--outdir", str(job_dir / "out"), str(job_dir / _INPUT_NAME),
    ]


def _run_soffice(settings: AttachmentSettings, job_dir: Path, cancel: threading.Event, deadline: float) -> None:
    argv = _soffice_argv(settings, job_dir)
    remaining_time(deadline, cancel)
    try:
        with office_reaper_slot():
            remaining_time(deadline, cancel)
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=job_dir, env=job_env(job_dir), start_new_session=True,
            )
            supervise(proc, settings, deadline, cancel, sandboxed=True)
    except RuntimeError as err:
        raise failed("soffice недоступен", str(err)) from err
    if proc.returncode != 0:
        raise failed("soffice завершился с ошибкой", f"rc={proc.returncode}")


def _prepare_job(
    job_dir: Path, input_bytes: bytes, deadline: float | None = None, cancel: threading.Event | None = None,
) -> tuple[_Identity, _Identity]:
    """Запоминает идентичность каталогов до передачи управления конвертеру."""
    cancel = cancel or threading.Event()
    if deadline is None:
        deadline = time.monotonic() + settings_from_mapping(environ=os.environ).office_timeout_s
    job_id = _identity(job_dir.lstat())
    with _directory(job_dir, job_id) as fd:
        os.fchmod(fd, 0o700)
        os.mkdir("out", mode=0o700, dir_fd=fd)
        out_id = _identity(os.stat("out", dir_fd=fd, follow_symlinks=False))
        os.mkdir("profile", mode=0o700, dir_fd=fd)
        descriptor = os.open(_INPUT_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
        with os.fdopen(descriptor, "wb") as stream:
            data = memoryview(input_bytes)
            for offset in range(0, len(data), io.DEFAULT_BUFFER_SIZE):
                remaining_time(deadline, cancel)
                stream.write(data[offset:offset + io.DEFAULT_BUFFER_SIZE])
    remaining_time(deadline, cancel)
    return job_id, out_id


def _read_output(
    job_dir: Path, limit: int, identities: tuple[_Identity, _Identity],
    deadline: float | None = None, cancel: threading.Event | None = None,
) -> bytes:
    """Каждый компонент пути открывается относительно уже проверенного каталога."""
    cancel = cancel or threading.Event()
    if deadline is None:
        deadline = time.monotonic() + settings_from_mapping(environ=os.environ).office_timeout_s
    job_id, out_id = identities
    with _directory(job_dir, job_id) as job_fd, _directory("out", out_id, job_fd) as out_fd:
        fd = os.open(_OUTPUT_NAME, _FILE_FLAGS, dir_fd=out_fd)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise failed("Результат конвертации не является файлом")
            result = bytearray()
            while len(result) <= limit:
                remaining_time(deadline, cancel)
                part = stream.read(min(io.DEFAULT_BUFFER_SIZE, limit + 1 - len(result)))
                if not part:
                    break
                result.extend(part)
    remaining_time(deadline, cancel)
    return bytes(result)


class OfficeConverter:
    """Владелец активных заданий конвертации и их временных каталогов."""

    def __init__(self) -> None:
        """Создаёт пустой реестр заданий."""
        self._active_jobs: dict[str, Path] = {}
        self._lock: threading.Lock = threading.Lock()

    def _open_job(
        self, settings: AttachmentSettings, deadline: float, cancel: threading.Event,
    ) -> tuple[str, Path]:
        """Создаёт каталог задания и сразу берёт его на учёт."""
        # Seatbelt сравнивает реальные пути: /var и /tmp на macOS являются симлинками.
        marker = settings.office_boot_marker
        if not marker or Path(marker).name != marker or marker == "..":
            raise failed("Недопустимое имя маркера загрузки")
        boot = _boot_id(None, cancel, deadline, settings)
        remaining_time(deadline, cancel)
        job_dir = Path(tempfile.mkdtemp(prefix=_JOB_PREFIX)).resolve()
        try:
            with _directory(job_dir, _identity(job_dir.lstat())) as fd:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with os.fdopen(os.open(marker, flags, 0o600, dir_fd=fd), "w") as stream:
                    stream.write(boot)
            remaining_time(deadline, cancel)
        except BaseException:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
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
            raise make_attachment_error(ERR_OFFICE_FORMAT, "Формат Office не разрешён")
        if not settings.office_enabled:
            raise make_attachment_error(ERR_OFFICE_DISABLED, "Конвертер Office выключен")
        deadline = time.monotonic() + settings.office_timeout_s
        cancel = cancel_event or threading.Event()
        remaining_time(deadline, cancel)
        _ = inspect_ooxml_container(input_bytes, mime, settings)
        try:
            pdf_bytes = self._convert_in_job(input_bytes, settings, cancel, deadline)
        except (OSError, subprocess.SubprocessError) as error:
            raise failed("Сбой ввода-вывода конвертера", type(error).__name__) from error
        info = inspect_pdf_bytes(pdf_bytes, settings)
        block = AttachmentBlock(
            kind=KIND_DOCUMENT, mime=PDF_MIME, data=pdf_bytes,
            sha256=hashlib.sha256(pdf_bytes).hexdigest(), byte_length=len(pdf_bytes),
            page_count=info.page_count, token_estimate=info.token_estimate,
            origin=ORIGIN_CONVERTED, origin_sha256=hashlib.sha256(input_bytes).hexdigest(),
        )
        remaining_time(deadline, cancel)
        return block

    def _convert_in_job(
        self, input_bytes: bytes, settings: AttachmentSettings, cancel: threading.Event, deadline: float,
    ) -> bytes:
        """Проводит задание целиком; каталог удаляется при любом исходе."""
        job_id, job_dir = self._open_job(settings, deadline, cancel)
        try:
            identities = _prepare_job(job_dir, input_bytes, deadline, cancel)
            _ = verify_sandbox_self_test(settings, job_dir, deadline=deadline, cancel_event=cancel)
            _run_soffice(settings, job_dir, deadline=deadline, cancel=cancel)
            return _read_output(job_dir, settings.max_document_bytes, identities, deadline, cancel)
        finally:
            self.cleanup_job(job_id)


def convert_office(
    input_bytes: bytes, mime: str, settings: AttachmentSettings,
    cancel_event: threading.Event | None = None,
) -> AttachmentBlock:
    """Разовая конвертация через собственный `OfficeConverter` без общего состояния."""
    return OfficeConverter().convert_office(input_bytes, mime, settings, cancel_event)
