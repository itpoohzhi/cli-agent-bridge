"""Полная запись кадра в stdin резидента: чанки, дедлайн, отмена и признак частичной записи.

Поток обязан быть небуферизованным (`bufsize=0`): при реальном fd запись идёт через `os.write`.
`write_frame` выбирает режим записи, `write_all` всегда применяет дедлайн.
"""
from __future__ import annotations

import logging
import os
import selectors
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import IO, Any, Protocol, cast

from core.attachment_contract import ATTACHMENT_ERROR_STATUS, WritePolicy, settings_from_mapping, write_policy_from_settings

from .process_reaper import terminate_process_group

logger = logging.getLogger(__name__)

__all__ = (
    "StdioFullWriteError", "StdioWriteCancelled", "StdioWriteTimeout", "WriteResult", "write_all",
    "StdioIoError", "StdioWriteError", "poisoned_kill_grace_s", "write_with_cleanup", "write_frame",
)


class StdioIoError(Exception):
    """Base error raised by resident-process I/O operations."""


class StdioWriteError(StdioIoError):
    """Raised when data cannot be written to process stdin."""
    partial_written: bool = False
    poisoned: bool = False


class StdioFullWriteError(OSError):
    """Кадр не записан целиком; `partial_written` требует вытеснить поколение слота."""

    code: str = ""
    http_status: int = 0

    def __init__(self, message: str, *, partial_written: bool = False) -> None:
        """Сохраняет текст и признак уже ушедших в процесс байтов."""
        super().__init__(message)
        self.partial_written: bool = partial_written


class StdioWriteTimeout(StdioFullWriteError):
    """Дедлайн записи истёк."""

    code: str = "stdin_write_timeout"
    http_status: int = ATTACHMENT_ERROR_STATUS["stdin_write_timeout"]


class StdioWriteCancelled(StdioFullWriteError):
    """Клиент отключился во время записи."""

    code: str = "client_disconnected"
    http_status: int = ATTACHMENT_ERROR_STATUS["client_disconnected"]


@dataclass(frozen=True, slots=True)
class WriteResult:
    """Итог записи: объём, число принятых чанков и признак обрыва на середине."""

    bytes_written: int
    chunks_written: int
    partial_before_error: bool = False


class _Sink(Protocol):
    """Минимальный контракт потока без файлового дескриптора."""

    def write(self, data: memoryview, /) -> int | None:
        """Принимает байты и возвращает их число; None означает отсутствие прогресса."""
        ...


class _WriteRun:
    """Прогресс одной записи и её общие проверки отмены и дедлайна."""

    __slots__: tuple[str, ...] = ("_cancel", "_chunks", "_clock", "_deadline", "_policy", "offset")

    def __init__(
        self, policy: WritePolicy, cancel_event: threading.Event | None,
        clock: Callable[[], float],
    ) -> None:
        """Фиксирует единый дедлайн от момента старта."""
        self._policy: WritePolicy = policy
        self._cancel: threading.Event | None = cancel_event
        self._clock: Callable[[], float] = clock
        self._deadline: float = clock() + policy.timeout_s
        self._chunks: int = 0
        self.offset: int = 0

    def checkpoint(self) -> None:
        """Прерывает запись при отмене (приоритетнее) или истёкшем дедлайне."""
        if self._cancel is not None and self._cancel.is_set():
            raise StdioWriteCancelled("запись в stdin отменена клиентом")
        if self._clock() >= self._deadline:
            raise StdioWriteTimeout("истёк дедлайн записи в stdin")

    def wait_slice(self) -> float:
        """Срез ожидания, не выходящий за дедлайн."""
        return max(0.0, min(self._policy.poll_slice_s, self._deadline - self._clock()))

    def idle(self) -> None:
        """Пауза после отсутствия прогресса, прерываемая отменой."""
        if self._cancel is None:
            time.sleep(self.wait_slice())
        else:
            _ = self._cancel.wait(self.wait_slice())

    def next_chunk(self, view: memoryview) -> memoryview:
        """Следующий непереданный фрагмент."""
        return view[self.offset : self.offset + self._policy.chunk_bytes]

    def advance(self, written: int, offered: int) -> None:
        """Учитывает принятые байты, отвергая невозможный ответ потока."""
        if not 0 <= written <= offered:
            raise StdioFullWriteError("поток вернул недопустимое число байтов")
        if written:
            self.offset += written
            self._chunks += 1

    def result(self, *, failed: bool = False) -> WriteResult:
        """Снимок прогресса для возврата или пометки ошибки."""
        return WriteResult(self.offset, self._chunks, failed and self.offset > 0)


def _real_fd(stream: object) -> int | None:
    """Возвращает настоящий int-дескриптор; у подделок и закрытых потоков его нет."""
    fileno = getattr(stream, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, TypeError, ValueError):
        return None
    return fd if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0 else None


def _write_sink(sink: _Sink, view: memoryview, run: _WriteRun) -> None:
    """Дописывает кадр через `.write()`, продолжая после коротких записей."""
    while run.offset < len(view):
        run.checkpoint()
        chunk = run.next_chunk(view)
        written = sink.write(chunk) or 0
        run.advance(written, len(chunk))
        run.checkpoint()
        if not written:
            run.idle()


def _wait_writable(fd: int, timeout_s: float) -> None:
    """Ждёт места в канале не дольше среза; закрытие читателя тоже будит."""
    with selectors.DefaultSelector() as selector:
        _ = selector.register(fd, selectors.EVENT_WRITE)
        _ = selector.select(timeout_s)


def _write_fd(fd: int, view: memoryview, run: _WriteRun) -> None:
    """Пишет в неблокирующий fd и всегда возвращает ему исходный режим."""
    original = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        while run.offset < len(view):
            run.checkpoint()
            chunk = run.next_chunk(view)
            try:
                written = os.write(fd, chunk)
            except BlockingIOError:
                _wait_writable(fd, run.wait_slice())
                continue
            run.advance(written, len(chunk))
            run.checkpoint()
    finally:
        # Канал могли закрыть параллельно: ошибка восстановления не должна скрыть исходную.
        with suppress(OSError):
            os.set_blocking(fd, original)


def write_all(
    stream: object, data: bytes, policy: WritePolicy,
    cancel_event: threading.Event | None = None,
    *, allow_no_fd: bool = False,
) -> int:
    """Записывает `data` целиком и возвращает число байтов.

    Любая `OSError` получает атрибут `partial_written`: при True процесс уже видел часть
    кадра, и владелец слота обязан выставить `poisoned_generation`.
    `allow_no_fd` разрешён только для тестовых потоков без блокирующей записи.
    """
    fd = _real_fd(stream)
    if fd is None and not allow_no_fd:
        raise StdioFullWriteError("stream has no real file descriptor for bounded write", partial_written=False)
    if not data:
        return 0
    if policy.chunk_bytes <= 0:
        raise ValueError("chunk_bytes должен быть больше нуля")
    writer = partial(_write_sink, cast(_Sink, stream)) if fd is None else partial(_write_fd, fd)
    return _write_all_clocked(writer, data, policy, cancel_event)


def _write_all_clocked(
    writer: Callable[[memoryview, _WriteRun], None], data: bytes, policy: WritePolicy,
    cancel_event: threading.Event | None, *, clock: Callable[[], float] | None = None,
) -> int:
    run = _WriteRun(policy, cancel_event, clock or time.monotonic)
    try:
        with memoryview(data) as view:
            writer(view, run)
    except OSError as error:
        setattr(error, "partial_written", run.result(failed=True).partial_before_error)
        raise
    return run.result().bytes_written


def write_frame(
    stdin: IO[bytes] | None, data: bytes, frame_max_bytes: int,
    policy: WritePolicy | None, cancel_event: threading.Event | None,
) -> None:
    """Записывает кадр и сообщает владельцу, можно ли переиспользовать поколение."""
    if stdin is None:
        raise StdioWriteError("process stdin is unavailable")
    policy = policy or write_policy_from_settings(settings_from_mapping(None, os.environ))
    try:
        if policy.enabled:
            _ = write_all(stdin, data, policy, cancel_event)
        else:
            if len(data) > min(frame_max_bytes, policy.chunk_bytes):
                raise StdioWriteError("frame exceeds safe legacy stdin write limit")
            written = stdin.write(data)
            if written != len(data):
                raise StdioFullWriteError("short legacy stdin write", partial_written=bool(written))
            stdin.flush()
    except (OSError, ValueError) as exc:
        partial = bool(getattr(exc, "partial_written", False))
        error = StdioWriteError("failed to write to process stdin")
        error.partial_written = partial
        error.poisoned = partial or not isinstance(exc, StdioFullWriteError)
        raise error from exc


def poisoned_kill_grace_s() -> float:
    """Единый таймаут остановки слота при повреждении кадра или сбое отвязки MCP."""
    return settings_from_mapping(None, os.environ).poisoned_kill_grace_s


def write_with_cleanup(handle: Any, payload: bytes, **options: threading.Event | None) -> None:
    """При ошибке записи исключает повторное использование повреждённого слота."""
    try:
        handle.write(payload, **options)
    except Exception:
        if getattr(handle, "_poisoned", False):
            _terminate_poisoned(handle)
        raise


def _terminate_poisoned(handle: Any) -> None:
    """Гасит повреждённый слот до release, сохраняя исходную ошибку записи."""
    grace_s = poisoned_kill_grace_s()
    try:
        _ = handle.terminate_gracefully(grace_s=grace_s)
        return
    except Exception as term_err:
        logger.warning("resident_poisoned_terminate_failed: %s", type(term_err).__name__)
    try:
        if not terminate_process_group(handle.proc, handle._pgid, handle._start_time, cancel_grace_s=0.0, already_dead=False):
            logger.warning("resident_poisoned_group_still_alive")
    except Exception as group_err:
        logger.warning("resident_poisoned_group_terminate_failed: %s", type(group_err).__name__)
    try:
        _ = handle.proc.wait(timeout=grace_s)
    except Exception as wait_err:
        logger.warning("resident_poisoned_wait_failed: %s", type(wait_err).__name__)
