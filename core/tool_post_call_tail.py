"""Zero-I/O сканер хвоста, подавленного пост-вызовным отсечением.

После отсечения поток не разбирается, но начало нового структурного вызова в нём
не должно теряться молча (B-05). Сканер лишь находит такое начало; решение о
повторном разборе или отказе принимает вызывающий код по своей политике.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

DEFAULT_TOOL_OPEN_MARKERS: Final[tuple[str, ...]] = ("<tool_call>", "<invoke ")
"""Маркеры начала структурного вызова."""

# Одиночный '<' слишком част в обычном тексте, чтобы считать его обрывом маркера.
_MIN_PARTIAL_MARKER_LEN: Final = 2


@dataclass(frozen=True, slots=True)
class TailScanResult:
    """Иммутабельный итог шага сканирования хвоста."""

    found: bool
    reopen_text: str
    """Кусок потока начиная с найденного маркера; пусто, если маркер не найден."""
    marker: str
    incomplete_at_eof: bool
    """Поток оборвался на неполном маркере (выставляет только `finish()`)."""


_NOT_FOUND: Final = TailScanResult(False, "", "", False)
_INCOMPLETE_AT_EOF: Final = TailScanResult(False, "", "", True)


class PostCallTailScanner:
    """Потоковый поиск маркеров с окном перекрытия ограниченной ширины (O(1) памяти).

    Между вызовами хранится не более `max(len(marker)) - 1` символов: этого хватает,
    чтобы собрать маркер, разрезанный на любое число чанков.
    """

    __slots__ = ("_markers", "_overlap", "_width")

    def __init__(self, markers: tuple[str, ...] = DEFAULT_TOOL_OPEN_MARKERS) -> None:
        if not markers or not all(markers):
            raise ValueError("markers must be a non-empty tuple of non-empty strings")
        self._markers = markers
        self._width = max(len(marker) for marker in markers) - 1
        self._overlap = ""

    def reset(self) -> None:
        """Забывает накопленное перекрытие."""
        self._overlap = ""

    def feed(self, text: str) -> TailScanResult:
        """Ищет самый ранний маркер на стыке перекрытия и очередного фрагмента."""
        combined = self._overlap + text
        hits = [(combined.find(marker), marker) for marker in self._markers]
        first = min((hit for hit in hits if hit[0] >= 0), key=lambda hit: hit[0], default=None)
        if first is None:
            self._overlap = combined[-self._width :] if self._width > 0 else ""
            return _NOT_FOUND
        index, marker = first
        self.reset()
        return TailScanResult(True, combined[index:], marker, False)

    def finish(self) -> TailScanResult:
        """Завершает поток: сообщает об обрыве на префиксе маркера и сбрасывает окно."""
        incomplete = any(
            self._overlap.endswith(marker[:size])
            for marker in self._markers
            for size in range(_MIN_PARTIAL_MARKER_LEN, len(marker))
        )
        self.reset()
        return _INCOMPLETE_AT_EOF if incomplete else _NOT_FOUND


def budgeted_close_prefix(
    buf: str, text: bytes, budget: int, close_tags: Sequence[str]
) -> bytes:
    """Возвращает префикс до самого позднего закрывающего тега в пределах `budget` байт."""
    if budget <= 0 or not text:
        return b""
    encoded_tags = tuple(tag.encode("utf-8") for tag in close_tags if tag)
    max_marker = max(map(len, encoded_tags), default=0)
    buf_bytes = buf[1 - max_marker :].encode("utf-8") if max_marker > 1 else b""
    head, best = text[:budget], 0
    for marker in encoded_tags:
        overlap = buf_bytes[1 - len(marker) :] if len(marker) > 1 else b""
        index = (overlap + head).rfind(marker)
        if index >= 0:
            best = max(best, index + len(marker) - len(overlap))
    return text[:best]


def split_orphan_remainder(buf: str, literal: str) -> str:
    """Возвращает текст после `literal`, только если буфер действительно с него начинается.

    Остаток нужно забрать и пересканировать до очистки буфера отсечением.
    """
    return buf[len(literal) :] if buf.startswith(literal) else ""


__all__: tuple[str, ...] = (
    "DEFAULT_TOOL_OPEN_MARKERS",
    "PostCallTailScanner",
    "TailScanResult",
    "budgeted_close_prefix",
    "split_orphan_remainder",
)
