"""Полная запись кадра в stdin резидента: чанки, дедлайн, отмена и признак частичной записи.

Поток обязан быть небуферизованным (`bufsize=0`): при реальном fd запись идёт через `os.write`.
`WritePolicy.enabled` здесь не читается: выбор прежнего пути записи принадлежит вызывающему.
"""
from __future__ import annotations

import os
import selectors
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol, cast

from core.attachment_contract import ATTACHMENT_ERROR_STATUS, WritePolicy

__all__ = (
    "StdioFullWriteError", "StdioWriteCancelled", "StdioWriteTimeout", "WriteResult", "write_all",
)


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

    def write(self, data: bytes, /) -> int | None:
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
        chunk = bytes(run.next_chunk(view))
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
    *, clock: Callable[[], float] | None = None,
) -> int:
    """Записывает `data` целиком и возвращает число байтов.

    Любая `OSError` получает атрибут `partial_written`: при True процесс уже видел часть
    кадра, и владелец слота обязан выставить `poisoned_generation`.
    """
    if not data:
        return 0
    if policy.chunk_bytes <= 0:
        raise ValueError("chunk_bytes должен быть больше нуля")
    run = _WriteRun(policy, cancel_event, clock or time.monotonic)
    fd = _real_fd(stream)
    try:
        with memoryview(data) as view:
            if fd is None:
                _write_sink(cast(_Sink, stream), view, run)
            else:
                _write_fd(fd, view, run)
    except OSError as error:
        setattr(error, "partial_written", run.result(failed=True).partial_before_error)
        raise
    return run.result().bytes_written
