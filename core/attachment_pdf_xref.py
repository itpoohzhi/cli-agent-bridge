from __future__ import annotations

# Таблицы и потоки перекрёстных ссылок PDF. Цели сверяются после обхода файла.

import re
import sys
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field

from core.attachment_contract import make_attachment_error
from core.attachment_pdf_lex import (
    END,
    SEP,
    ArrayState,
    Entries,
    ObjRef,
    PdfScan,
    Value,
    invalid_pdf,
    parse_uint,
    read_value,
    skip,
)

Offsets = set[tuple[int, ObjRef]]
_SUBSECTION = re.compile(SEP + rb"(\d++)" + SEP + rb"(\d++)" + END)
_TRAILER = re.compile(SEP + rb"trailer" + END)
_ENTRY = re.compile(SEP + rb"(\d{10})[ \t]++(\d{5})[ \t]++([nf])" + END)
_START = re.compile(rb"startxref" + SEP + rb"(\d++)" + END)
_XREF = re.compile(rb"xref" + END)
_DICT = re.compile(rb"trailer" + END)
_UINT = re.compile(rb"\d++" + END)


@dataclass(slots=True)
class XrefState:
    required: Offsets = field(default_factory=set)
    xref_offsets: set[int] = field(default_factory=set)
    startxref_targets: list[int] = field(default_factory=list)
    prev_targets: set[int] = field(default_factory=set)
    visible: Offsets = field(default_factory=set)
    parsed_objstm: dict[int, set[int]] = field(default_factory=dict)

    def check_targets(self) -> None:
        # Нулевой startxref допустим лишь до последней секции (линеаризация).
        starts = self.startxref_targets
        if not self.prev_targets <= self.xref_offsets:
            raise invalid_pdf("Ссылка вне границ xref PDF")
        for i, target in enumerate(starts):
            if target == 0 and i < len(starts) - 1:
                continue
            if target not in self.xref_offsets:
                raise invalid_pdf("Ссылка вне границ xref PDF")


def _targets(entries: Entries, state: XrefState) -> None:
    for key in (b"/Prev", b"/XRefStm"):
        if key in entries:
            state.prev_targets.add(parse_uint(entries[key]))


def _table(data: bytes, pos: int, required: Offsets) -> int:
    section = _SUBSECTION.match(data, pos)
    if not section:
        raise invalid_pdf("Нет подразделов xref PDF")
    while section:
        pos = section.end()
        first, count = parse_uint(section[1]), parse_uint(section[2])
        if first + count > sys.maxsize:
            raise invalid_pdf("Некорректный диапазон xref PDF")
        for number in range(first, first + count):
            entry = _ENTRY.match(data, pos)
            if not entry or parse_uint(entry[2]) > 65535:
                raise invalid_pdf("Некорректная запись xref PDF")
            pos = entry.end()
            if entry[3] == b"n":
                required.add((parse_uint(entry[1]), (number, parse_uint(entry[2]))))
        section = _SUBSECTION.match(data, pos)
    if not _TRAILER.match(data, pos):
        raise invalid_pdf("Некорректная таблица xref PDF")
    return pos


def read_control(data: bytes, pos: int, state: XrefState, scan: PdfScan) -> int:
    """Вызывается на границе верхнего уровня после пропуска комментариев и %%EOF."""
    if token := _XREF.match(data, pos):
        state.xref_offsets.add(pos)
        return _table(data, token.end(), state.required)
    if token := _START.match(data, pos):
        state.startxref_targets.append(parse_uint(token[1]))
        return token.end()
    if token := _DICT.match(data, pos):
        value, pos = read_value(data, token.end(), None, scan)
        if isinstance(value, dict):
            _targets(value, state)
            return pos
    raise invalid_pdf("Некорректная граница объекта PDF")


def decode_stream(
    entries: Entries, raw: memoryview, remaining: int
) -> tuple[bytes, int]:
    """Общий бюджет FlateDecode для ObjStm и XRef до снятия предиктора."""
    if b"/Filter" not in entries:
        return bytes(raw), remaining
    chunk_size = max(len(raw), remaining + 1)
    payload = b"".join(_inflate(entries, raw, remaining, chunk_size))
    return payload, remaining - len(payload)


def _inflate(
    entries: Entries, raw: memoryview, remaining: int, chunk_size: int
) -> Iterator[bytes]:
    if entries[b"/Filter"] not in (b"/FlateDecode", b"[/FlateDecode]"):
        raise invalid_pdf("Неподдерживаемый фильтр потока PDF")
    if remaining < 0:
        raise make_attachment_error("attachment_zip_bomb", "Недопустимый лимит PDF")
    decoder = zlib.decompressobj()
    pos = 0
    while not decoder.eof and pos < len(raw):
        # Ограничиваем и вход: zlib копирует unconsumed_tail при каждом вызове.
        block = raw[pos : pos + chunk_size]
        try:
            payload = decoder.decompress(block, min(chunk_size, remaining + 1))
        except (zlib.error, OverflowError) as error:
            raise invalid_pdf("Повреждённый FlateDecode в PDF") from error
        pos += len(block) - len(decoder.unconsumed_tail)
        remaining -= len(payload)
        if remaining < 0:
            raise make_attachment_error(
                "attachment_zip_bomb", "Превышен лимит распаковки PDF"
            )
        yield payload
    if not decoder.eof or decoder.unused_data.strip() or re.search(rb"\S", raw[pos:]):
        raise invalid_pdf("Неполный поток PDF или лишние данные")


def _numbers(array: ArrayState) -> Iterator[int]:
    """Повторное чтение только числовых массивов, без списка всех элементов."""
    pos = skip(array.data, array.start)
    while pos < array.stop:
        token = _UINT.match(array.data, pos, array.stop)
        if not token:
            raise invalid_pdf("Некорректное число в массиве xref PDF")
        yield parse_uint(token[0])
        pos = skip(array.data, token.end())


def _widths(value: Value | None) -> tuple[int, int, int]:
    if not isinstance(value, ArrayState) or value.count != 3:
        raise invalid_pdf("Некорректный массив W потока xref PDF")
    a, b, c = _numbers(value)
    if not 0 < a + b + c <= sys.maxsize:
        raise invalid_pdf("Некорректная ширина записи xref PDF")
    return a, b, c


def _ranges(entries: Entries) -> Iterator[range]:
    size = parse_uint(entries.get(b"/Size", b""))
    index = entries.get(b"/Index")
    if not size:
        raise invalid_pdf("Пустой поток xref PDF")
    if index is None:
        yield range(size)
        return
    if not isinstance(index, ArrayState) or not index.count or index.count % 2:
        raise invalid_pdf("Некорректный массив Index потока xref PDF")
    numbers = _numbers(index)
    end = 0
    for first, count in zip(numbers, numbers, strict=True):
        if first < end or not count or first + count > size:
            raise invalid_pdf("Некорректный диапазон Index потока xref PDF")
        end = first + count
        yield range(first, end)


def _png_up(entries: Entries, columns: int) -> bool:
    keys = entries.keys() & {b"/DecodeParms", b"/DP"}
    if not keys:
        return False
    if len(keys) != 1 or b"/Filter" not in entries:
        raise invalid_pdf("Неоднозначные параметры фильтра xref PDF")
    params = entries[keys.pop()]
    expected = {
        b"/Predictor": 12,
        b"/Columns": columns,
        b"/Colors": 1,
        b"/BitsPerComponent": 8,
    }
    if (
        not isinstance(params, dict)
        or not {b"/Predictor", b"/Columns"} <= params.keys()
    ):
        raise invalid_pdf("Неполные параметры предиктора xref PDF")
    for key, value in params.items():
        if parse_uint(value) != expected.get(key):
            raise invalid_pdf("Недопустимый параметр предиктора xref PDF")
    return True


def _frames(chunks: Iterator[bytes | memoryview], step: int) -> Iterator[memoryview]:
    """Между блоками сохраняем только хвост незавершённой записи."""
    if step <= 0:
        raise invalid_pdf("Некорректная ширина записи xref PDF")
    tail = bytearray()
    for chunk in chunks:
        view = memoryview(chunk)
        pos = 0
        if tail:
            pos = min(step - len(tail), len(view))
            tail.extend(view[:pos])
            if len(tail) == step:
                yield memoryview(tail)
                tail = bytearray()
        while len(view) - pos >= step:
            yield view[pos : pos + step]
            pos += step
        tail.extend(view[pos:])
    if tail:
        raise invalid_pdf("Неполная строка xref PDF")


def _rows(
    chunks: Iterator[bytes | memoryview], width: int, png: bool
) -> Iterator[memoryview]:
    previous = None
    for frame in _frames(chunks, width + int(png)):
        row = frame[int(png) :]
        if png and frame[0] not in (0, 2):
            raise invalid_pdf("Недопустимый фильтр строки xref PDF")
        if png and frame[0] == 2 and previous is not None:
            row = memoryview(bytes((a + b) & 255 for a, b in zip(row, previous)))
        yield row
        previous = row


def _record(
    row: memoryview, widths: tuple[int, int, int], number: int, state: XrefState
) -> None:
    a, b, _ = widths
    kind = int.from_bytes(row[:a], "big") if a else 1
    if kind == 0:
        return
    target = int.from_bytes(row[a : a + b], "big")
    extra = int.from_bytes(row[a + b :], "big")
    if max(target, extra) > sys.maxsize:
        raise invalid_pdf("Переполнение поля xref PDF")
    if kind == 1 and extra <= 65535:
        if (target, (number, extra)) not in state.visible:
            raise invalid_pdf("Ссылка вне границ объекта PDF")
    elif kind == 2:
        if number not in state.parsed_objstm.get(target, ()):
            raise invalid_pdf("Не найдены объекты ObjStm из xref PDF")
    else:
        raise invalid_pdf("Некорректная запись потока xref PDF")


def parse_xref_stream(
    entries: Entries, raw: memoryview, remaining: int, state: XrefState
) -> int:
    _targets(entries, state)
    widths = _widths(entries.get(b"/W"))
    step = sum(widths)
    if step <= 0:
        raise invalid_pdf("Некорректная ширина записи xref PDF")
    png = _png_up(entries, step)
    compressed = b"/Filter" in entries
    chunks = (
        _inflate(entries, raw, remaining, zlib.DEF_BUF_SIZE)
        if compressed
        else iter((raw,))
    )
    rows = _rows(chunks, step, png)
    for section in _ranges(entries):
        for number in section:
            row = next(rows, None)
            if row is None:
                raise invalid_pdf("Недостаточно записей в потоке xref PDF")
            _record(row, widths, number, state)
            if compressed:
                remaining -= len(row) + int(png)
    if next(rows, None) is not None:
        raise invalid_pdf("Лишние записи в потоке xref PDF")
    return remaining
