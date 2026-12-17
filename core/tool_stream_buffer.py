"""Потоковый байтовый буфер `<tool_call>` с линейным O(N)-сканером закрытия."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Final, final

from core.tool_json_repair import resolve_odd_quote_tool_close
from core.tool_json_repair_policy import ToolJsonRepairPolicy, read_tool_json_repair_policy

DEFAULT_OPEN_TAG: Final[str] = "<tool_call>"
DEFAULT_CLOSE_TAG: Final[str] = "</tool_call>"
DEFAULT_MAX_TOOL_BUFFER_BYTES: Final[int] = 8_388_608
_QUOTE_BYTE: Final[int] = ord('"')
_STRING_STOP_RE: Final[re.Pattern[bytes]] = re.compile(rb'["\\]')
_DEFAULT_OUTSIDE_RE: Final[re.Pattern[bytes]] = re.compile(rb'["<]')

__all__ = (
    "DEFAULT_CLOSE_TAG",
    "DEFAULT_MAX_TOOL_BUFFER_BYTES",
    "DEFAULT_OPEN_TAG",
    "ToolStreamBuffer",
    "recover_odd_tool_close_block",
)


def _compile_outside_re(close_bytes: bytes) -> re.Pattern[bytes]:
    """Компилирует байтовый regex поиска кавычки или начала закрывающего тега."""
    if not close_bytes or close_bytes[:1] == b"<":
        return _DEFAULT_OUTSIDE_RE
    return re.compile(rb'["' + re.escape(close_bytes[:1]) + rb"]")


def _scan_in_string(buf: bytearray, pos: int, escaped: bool) -> tuple[int, bool, bool]:
    """Продвигает сканер внутри JSON-строки, отслеживая экранирование."""
    n = len(buf)
    if escaped and pos < n:
        pos, escaped = pos + 1, False
    while pos < n:
        match = _STRING_STOP_RE.search(buf, pos)
        if match is None:
            return n, True, False
        j = match.start()
        if buf[j] == _QUOTE_BYTE:
            return j + 1, False, False
        if j + 1 >= n:
            return n, True, True
        pos = j + 2
    return n, True, escaped


def _scan_outside_string(
    buf: bytearray,
    pos: int,
    close_bytes: bytes,
    pattern: re.Pattern[bytes],
) -> tuple[int, bool, int]:
    """Ищет кавычку или закрывающий тег вне JSON-строки; паркуется на префиксе."""
    n, tag_len = len(buf), len(close_bytes)
    while pos < n:
        match = pattern.search(buf, pos)
        if match is None:
            return n, False, -1
        j = match.start()
        if buf[j] == _QUOTE_BYTE:
            return j + 1, True, -1
        if tag_len and buf.startswith(close_bytes, j):
            return j, False, j
        if n - j < tag_len and close_bytes.startswith(bytes(buf[j:])):
            return j, False, -1
        pos = j + 1
    return n, False, -1


@final
class ToolStreamBuffer:
    """Потоковый байтовый буфер открытого блока `<tool_call>` с O(N)-сканером."""

    __slots__ = (
        "_buf",
        "_open_bytes",
        "_close_bytes",
        "_scan_pos",
        "_in_string",
        "_escaped",
        "_found_end",
        "_peak_bytes",
        "_max_bytes",
        "_outside_re",
    )

    _buf: bytearray
    _open_bytes: bytes
    _close_bytes: bytes
    _scan_pos: int
    _in_string: bool
    _escaped: bool
    _found_end: int
    _peak_bytes: int
    _max_bytes: int
    _outside_re: re.Pattern[bytes]

    def __init__(
        self,
        open_tag: str = DEFAULT_OPEN_TAG,
        close_tag: str = DEFAULT_CLOSE_TAG,
        *,
        max_bytes: int = DEFAULT_MAX_TOOL_BUFFER_BYTES,
    ) -> None:
        """Инициализирует буфер с тегами границ и лимитом памяти в байтах."""
        self._buf = bytearray()
        self._open_bytes = open_tag.encode("utf-8")
        self._close_bytes = close_tag.encode("utf-8")
        self._scan_pos = len(self._open_bytes)
        self._in_string = False
        self._escaped = False
        self._found_end = -1
        self._peak_bytes = 0
        self._max_bytes = max_bytes
        self._outside_re = _compile_outside_re(self._close_bytes)

    def append(self, chunk: str) -> bool:
        """Добавляет текстовый чанк и инкрементально ищет закрывающий тег."""
        if not chunk:
            return self._found_end >= 0
        encoded = chunk.encode("utf-8")
        if len(self._buf) + len(encoded) > self._max_bytes:
            raise ValueError("tool_call buffer exceeded max_bytes")
        self._buf.extend(encoded)
        if len(self._buf) > self._peak_bytes:
            self._peak_bytes = len(self._buf)
        if self._found_end >= 0:
            return True
        return self._advance_scan()

    def _advance_scan(self) -> bool:
        """Продвигает байтовый сканер закрытия только по непросмотренному хвосту."""
        pos = max(len(self._open_bytes), self._scan_pos)
        n = len(self._buf)
        while pos < n:
            if self._in_string:
                pos, self._in_string, self._escaped = _scan_in_string(
                    self._buf, pos, self._escaped
                )
                continue
            pos, self._in_string, found = _scan_outside_string(
                self._buf, pos, self._close_bytes, self._outside_re
            )
            if found != -1:
                self._scan_pos = pos
                self._found_end = found
                return True
            if not self._in_string:
                self._scan_pos = pos
                return False
        self._scan_pos = pos
        return False

    def has_close(self) -> bool:
        """Возвращает True, если закрывающий тег вне JSON-строки уже найден."""
        return self._found_end >= 0

    def open_bytes(self) -> int:
        """Возвращает текущий размер накопленного открытого буфера в байтах."""
        return len(self._buf)

    def peak_bytes(self) -> int:
        """Возвращает пиковый размер буфера в байтах за время жизни экземпляра."""
        return self._peak_bytes

    def seal(self) -> tuple[str, str]:
        """Декодирует завершённый блок и хвост после закрытия, сбрасывая буфер."""
        if self._found_end < 0:
            raise ValueError("cannot seal ToolStreamBuffer before close tag is found")
        split_at = self._found_end + len(self._close_bytes)
        block = self._buf[:split_at].decode("utf-8")
        remainder = self._buf[split_at:].decode("utf-8")
        self.reset()
        return block, remainder

    def seal_raw(self) -> str:
        """Декодирует весь накопленный незакрытый буфер и сбрасывает состояние."""
        raw = self._buf.decode("utf-8")
        self.reset()
        return raw

    def reset(self) -> None:
        """Очищает байтовый буфер и сбрасывает состояние инкрементального курсора."""
        self._buf.clear()
        self._scan_pos = len(self._open_bytes)
        self._in_string = False
        self._escaped = False
        self._found_end = -1


def recover_odd_tool_close_block(
    raw_buf: str,
    open_tag: str,
    close_tag: str,
    parse_fn: Callable[[str], object | None],
    *,
    policy: ToolJsonRepairPolicy | None = None,
) -> tuple[str, str] | None:
    """Восстанавливает границы блока с нечётной кавычкой: `(inner, remainder)`."""
    effective = read_tool_json_repair_policy() if policy is None else policy
    end = resolve_odd_quote_tool_close(
        raw_buf, len(open_tag), close_tag, parse_fn, policy=effective
    )
    if end < 0:
        return None
    return raw_buf[len(open_tag) : end], raw_buf[end + len(close_tag) :]
