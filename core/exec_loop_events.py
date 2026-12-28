"""Инкрементальный SSE-фреймер с ограничением буфера и защитой от незакрытых tool_call."""

# pyright: strict

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

DEFAULT_MAX_SSE_BUFFER_BYTES: Final[int] = 1024 * 1024
_TOOL_OPEN: Final[str] = "<tool_call>"
_TOOL_CLOSE: Final[str] = "</tool_call>"


@dataclass(frozen=True, slots=True)
class SseFrameSummary:
    """Сводка завершённого SSE-потока, инвариантная к размеру фрагментов."""

    events: tuple[str, ...]
    saw_done: bool
    overflow: bool
    unclosed_tool_call: bool
    tool_call_count: int


class BoundedSseFramer:
    """Разбирает байтовый SSE-поток независимо от границ чанков (1/64/1024 B)."""

    def __init__(self, max_buffer_bytes: int = DEFAULT_MAX_SSE_BUFFER_BYTES) -> None:
        if max_buffer_bytes < 16:
            raise ValueError("invalid_max_buffer_bytes")
        self._max_buffer_bytes: int = max_buffer_bytes
        self._buffer: bytearray = bytearray()
        self._events: list[str] = []
        self._saw_done: bool = False
        self._overflow: bool = False
        self._current_lines: list[str] = []
        self._text_parts: list[str] = []

    @property
    def overflow(self) -> bool:
        return self._overflow

    def feed(self, chunk: bytes) -> list[str]:
        """Добавляет очередной фрагмент байтов и возвращает новые data-пейлоады."""
        if self._overflow or not chunk:
            return []
        if len(self._buffer) + len(chunk) > self._max_buffer_bytes:
            self._overflow = True
            self._buffer.clear()
            return []
        self._buffer.extend(chunk)
        emitted: list[str] = []
        while True:
            idx = self._buffer.find(b"\n")
            if idx < 0:
                break
            raw_line = bytes(self._buffer[:idx]).rstrip(b"\r")
            del self._buffer[: idx + 1]
            payload = self._consume_line(raw_line.decode("utf-8", errors="replace"))
            if payload is not None:
                emitted.append(payload)
        return emitted

    def _consume_line(self, line: str) -> str | None:
        if line == "":
            if not self._current_lines:
                return None
            payload = "\n".join(self._current_lines)
            self._current_lines.clear()
            if payload == "[DONE]":
                self._saw_done = True
                return None
            self._events.append(payload)
            self._text_parts.append(payload)
            return payload
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            self._current_lines.append(value)
        return None

    def finish(self) -> SseFrameSummary:
        """Завершает разбор потока и проверяет незакрытые блоки tool_call."""
        if not self._overflow and self._buffer:
            tail = bytes(self._buffer).rstrip(b"\r").decode("utf-8", errors="replace")
            self._buffer.clear()
            _ = self._consume_line(tail)
        if not self._overflow and self._current_lines:
            _ = self._consume_line("")
        joined = "\n".join(self._text_parts)
        opens = joined.count(_TOOL_OPEN)
        closes = joined.count(_TOOL_CLOSE)
        unclosed = opens > closes
        return SseFrameSummary(
            events=tuple(self._events),
            saw_done=self._saw_done,
            overflow=self._overflow,
            unclosed_tool_call=unclosed,
            tool_call_count=min(opens, closes) if not unclosed else 0,
        )
