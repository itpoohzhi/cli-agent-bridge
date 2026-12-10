"""Инкрементальный SSE-парсер ``SseFrameFsm`` (stdlib-only, O(n)).

Модуль не делает I/O: вызывающий код отдаёт в ``feed`` произвольные куски байтов
(границы кусков не важны), а в конце потока вызывает ``finish``.

Гарантии:
- результат не зависит от разбиения потока на chunks (в т.ч. внутри ``\\r\\n``
  и внутри многобайтового UTF-8 символа);
- каждый входной байт обрабатывается один раз (без повторного сканирования буфера);
- лимиты ``max_line_bytes`` / ``max_event_bytes`` дают терминальный исход
  ``SSE_LIMIT_EXCEEDED`` — повторять запрос после него нельзя;
- инвариант ``B-05``: после события ``data: [DONE]`` автомат терминален
  (``done=True``), все последующие байты и кадры игнорируются, второй
  ``[DONE]`` не эмитится;
- EOF до ``[DONE]`` с недособранным буфером — ``INCOMPLETE_STREAM``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

# Имена переменных окружения для лимитов (значения по умолчанию — ниже).
ENV_MAX_LINE_BYTES = "BRIDGE_SSE_MAX_LINE_BYTES"
ENV_MAX_EVENT_BYTES = "BRIDGE_SSE_MAX_EVENT_BYTES"

DEFAULT_MAX_LINE_BYTES = 16 * 1024
DEFAULT_MAX_EVENT_BYTES = 64 * 1024

DONE_SENTINEL = "[DONE]"

# Терминаторы строки по спецификации SSE: CRLF, одиночный CR или одиночный LF.
_EOL = re.compile(rb"\r\n|\r|\n")


class SseOutcome(StrEnum):
    """Состояние/исход разбора потока."""

    STREAMING = "streaming"
    DONE = "done"
    SSE_LIMIT_EXCEEDED = "SSE_LIMIT_EXCEEDED"
    INCOMPLETE_STREAM = "INCOMPLETE_STREAM"
    # Поток закрыт на границе события, но без [DONE] (решение — за вызывающим).
    EOF_CLEAN = "eof_clean"


@dataclass(frozen=True, slots=True)
class SseEvent:
    """Одно собранное SSE-событие."""

    data: str
    event: str = ""
    id: str = ""

    @property
    def is_done(self) -> bool:
        """Признак служебного события ``data: [DONE]``."""
        return self.data.strip() == DONE_SENTINEL


@dataclass(frozen=True, slots=True)
class SseLimits:
    """Лимиты разбора (байты). Значения по умолчанию — 16 KiB / 64 KiB."""

    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES
    max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES

    def __post_init__(self) -> None:
        if self.max_line_bytes <= 0 or self.max_event_bytes <= 0:
            raise ValueError("SSE-лимиты должны быть положительными")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> SseLimits:
        """Читает лимиты из окружения; пустое значение — дефолт, мусор — ValueError."""
        env = os.environ if environ is None else environ

        def _read(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            return int(raw) if raw else default

        return cls(
            max_line_bytes=_read(ENV_MAX_LINE_BYTES, DEFAULT_MAX_LINE_BYTES),
            max_event_bytes=_read(ENV_MAX_EVENT_BYTES, DEFAULT_MAX_EVENT_BYTES),
        )


class SseFrameFsm:
    """Конечный автомат разбора SSE-кадров поверх произвольных chunks."""

    def __init__(self, limits: SseLimits | None = None) -> None:
        self._limits = limits or SseLimits()
        self._outcome = SseOutcome.STREAMING
        self._line = bytearray()  # недособранная строка (без терминатора)
        self._skip_lf = False  # прошлый chunk закончился на CR: LF в начале — часть CRLF
        self._data_lines: list[str] = []
        self._event_name = ""
        self._last_id = ""
        self._event_bytes = 0  # сумма байтов строк текущего (ещё не отданного) события

    # ---- публичное состояние ------------------------------------------------

    @property
    def outcome(self) -> SseOutcome:
        """Текущий исход (``STREAMING`` до терминального события)."""
        return self._outcome

    @property
    def done(self) -> bool:
        """``True`` после ``data: [DONE]``."""
        return self._outcome is SseOutcome.DONE

    @property
    def terminal(self) -> bool:
        """``True``, когда автомат больше ничего не принимает."""
        return self._outcome is not SseOutcome.STREAMING

    @property
    def retry_allowed(self) -> bool:
        """Повтор запроса допустим только после ``INCOMPLETE_STREAM``."""
        return self._outcome is SseOutcome.INCOMPLETE_STREAM

    # ---- основной ввод ------------------------------------------------------

    def feed(self, chunk: bytes) -> list[SseEvent]:
        """Принимает очередной chunk и возвращает завершённые события.

        После терминального исхода (``[DONE]`` или превышение лимита) вход
        игнорируется и возвращается пустой список.
        """
        events: list[SseEvent] = []
        if self.terminal or not chunk:
            return events
        pos = 0
        if self._skip_lf:
            self._skip_lf = False
            if chunk[0:1] == b"\n":
                pos = 1
        for match in _EOL.finditer(chunk, pos):
            segment = chunk[pos : match.start()]
            pos = match.end()
            if len(self._line) + len(segment) > self._limits.max_line_bytes:
                self._outcome = SseOutcome.SSE_LIMIT_EXCEEDED
                return events
            raw = bytes(self._line) + segment if self._line else segment
            self._line.clear()
            event = self._consume_line(raw)
            if self._outcome is SseOutcome.SSE_LIMIT_EXCEEDED:
                return events
            if event is not None:
                events.append(event)
                if event.is_done:
                    self._outcome = SseOutcome.DONE
                    return events  # всё после [DONE] отбрасывается
            if match.group() == b"\r" and pos == len(chunk):
                self._skip_lf = True
        tail = chunk[pos:]
        if tail:
            self._append_tail(tail)
        return events

    def finish(self) -> SseOutcome:
        """Фиксирует EOF и возвращает итоговый исход."""
        if self._outcome is SseOutcome.STREAMING:
            pending = bool(self._line) or bool(self._data_lines) or bool(self._event_name)
            self._outcome = (
                SseOutcome.INCOMPLETE_STREAM if pending else SseOutcome.EOF_CLEAN
            )
        return self._outcome

    # ---- внутренняя кухня ---------------------------------------------------

    def _append_tail(self, tail: bytes) -> None:
        """Копит недособранную строку, проверяя лимиты строки и события."""
        total = len(self._line) + len(tail)
        if (
            total > self._limits.max_line_bytes
            or self._event_bytes + total > self._limits.max_event_bytes
        ):
            self._outcome = SseOutcome.SSE_LIMIT_EXCEEDED
            return
        self._line += tail

    def _consume_line(self, raw: bytes) -> SseEvent | None:
        """Обрабатывает одну завершённую строку; пустая строка — диспетчеризация."""
        if not raw:
            return self._dispatch()
        self._event_bytes += len(raw) + 1
        if self._event_bytes > self._limits.max_event_bytes:
            self._outcome = SseOutcome.SSE_LIMIT_EXCEEDED
            return None
        if raw[0:1] == b":":  # комментарий / keep-alive
            return None
        name, _, value = raw.partition(b":")
        if value[0:1] == b" ":
            value = value[1:]
        field = name.decode("utf-8", "replace")
        text = value.decode("utf-8", "replace")
        if field == "data":
            self._data_lines.append(text)
        elif field == "event":
            self._event_name = text
        elif field == "id" and "\x00" not in text:
            self._last_id = text
        return None

    def _dispatch(self) -> SseEvent | None:
        """Собирает событие из накопленных полей и сбрасывает буфер события."""
        data_lines, name = self._data_lines, self._event_name
        self._data_lines, self._event_name, self._event_bytes = [], "", 0
        if not data_lines:  # по спецификации без data событие не отдаётся
            return None
        return SseEvent(data="\n".join(data_lines), event=name, id=self._last_id)
