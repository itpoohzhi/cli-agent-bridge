from __future__ import annotations

# Структурная проверка PDF и ограниченная распаковка потоков объектов в памяти.

import re
from collections.abc import Iterator
from dataclasses import dataclass

from core.attachment_contract import AttachmentSettings, make_attachment_error
from core.attachment_pdf_lex import (
    END,
    HEADER,
    SEP,
    WS,
    ArrayState,
    Entries,
    ObjRef,
    PdfScan,
    Value,
    has_overlap,
    invalid_pdf,
    parse_uint,
    read_value,
    skip,
)
from core.attachment_pdf_xref import (
    Offsets,
    XrefState,
    decode_stream,
    parse_xref_stream,
    read_control,
)

__all__ = ("PdfInfo", "estimate_pdf_tokens", "inspect_pdf_bytes")

_EOF_WINDOW = 4096
_STREAM = re.compile(rb"stream[\x00\t\x0c ]*+(?:\r\n?|\n)")
_END_STREAM = re.compile(rb"endstream" + SEP + rb"(endobj" + END + rb")?")
_BOUNDARY = re.compile(rb"(?<!\w)" + _END_STREAM.pattern)
_END_OBJ = re.compile(rb"endobj" + END)
_INDEX_TOKEN = re.compile(b"[^" + WS + b"]++")
_Lengths = dict[ObjRef, bytes | None]
_Pending = list[tuple[int, int, int, Entries]]
_Section = tuple[int, Entries, memoryview]


@dataclass(frozen=True, slots=True)
class PdfInfo:
    """Проверенные метаданные PDF."""

    byte_length: int
    page_count: int
    token_estimate: int
    has_user_hyperlinks: bool


def estimate_pdf_tokens(page_count: int, settings: AttachmentSettings) -> int:
    """Оценивает стоимость PDF с оплатой как минимум одной страницы."""
    return settings.pdf_base_tokens + max(page_count, 1) * settings.pdf_tokens_per_page


def _boundary(data: bytes, start: int, limit: int) -> int | None:
    """Поиск без повторного просмотра содержимого комментариев."""
    for candidate in _BOUNDARY.finditer(data, start, limit):
        if candidate[1]:
            return candidate.end()
    return None


def _stream(data: bytes, start: int, length: bytes) -> tuple[memoryview, int]:
    stop = start + parse_uint(length)
    if stop > len(data):
        raise invalid_pdf("Длина потока выходит за границу PDF")
    pos = stop
    if data.startswith(b"\r", pos):
        pos += 1
    if data.startswith(b"\n", pos):
        pos += 1
    end = _END_STREAM.match(data, pos)
    if (
        not end
        or not end[1]
        or has_overlap(data, start, stop)
        or _boundary(data, start, stop)
    ):
        raise invalid_pdf("Некорректная граница потока PDF")
    return memoryview(data)[start:stop], end.end()


def _read_stream(
    data: bytes, pos: int, number: int, entries: Entries, pending: _Pending
) -> tuple[memoryview | None, int]:
    if not (stream := _STREAM.match(data, pos)):
        raise invalid_pdf("Некорректный заголовок потока PDF")
    start = stream.end()
    length = entries.get(b"/Length", b"")
    if isinstance(length, bytes):
        return _stream(data, start, length)
    if isinstance(length, (ArrayState, dict)):
        raise invalid_pdf("Некорректная длина потока PDF")
    # Предварительная граница нужна лишь для поиска следующих объектов.
    # До проверки точной длины данные потока не выдаются.
    boundary = _boundary(data, start, len(data))
    if boundary is None:
        raise invalid_pdf("Не найден конец потока PDF")
    pending.append((start, boundary, number, entries))
    return None, boundary


def _record_length(lengths: _Lengths, ref: ObjRef, value: Value) -> None:
    if ref in lengths or not isinstance(value, bytes) or not value.isdigit():
        lengths[ref] = None
    else:
        lengths[ref] = value


def _resolve_streams(
    data: bytes, pending: _Pending, lengths: _Lengths
) -> Iterator[_Section]:
    for start, expected, number, entries in pending:
        ref = entries[b"/Length"]
        if not isinstance(ref, tuple) or (length := lengths.get(ref)) is None:
            raise invalid_pdf("Не найдена однозначная длина потока PDF")
        raw, pos = _stream(data, start, length)
        if pos != expected:
            raise invalid_pdf("Неоднозначная граница потока PDF")
        yield number, entries, raw


def _sections(
    data: bytes, scan: PdfScan, state: XrefState, visible: Offsets
) -> Iterator[_Section]:
    """Косвенные длины сверяются только с разобранными объектами, включая будущие."""
    lengths: _Lengths = {}
    pending: _Pending = []
    pos = skip(data, 0)
    while pos < len(data):
        if not (header := HEADER.match(data, pos)):
            pos = skip(data, read_control(data, pos, state, scan))
            continue
        ref = (parse_uint(header[1]), parse_uint(header[2]))
        header_pos = pos
        visible.add((header_pos, ref))
        value, pos = read_value(data, header.end(), ref, scan)
        pos = skip(data, pos)
        _record_length(lengths, ref, value)
        xref = isinstance(value, dict) and value.get(b"/Type") == b"/XRef"
        if end := _END_OBJ.match(data, pos):
            if xref:
                raise invalid_pdf("Отсутствует поток xref PDF")
            pos = end.end()
        elif isinstance(value, dict):
            raw, pos = _read_stream(data, pos, ref[0], value, pending)
            if xref:
                state.xref_offsets.add(header_pos)
            if raw is not None:
                yield ref[0], value, raw
        else:
            raise invalid_pdf("Некорректный заголовок потока или объекта PDF")
        pos = skip(data, pos)
    yield from _resolve_streams(data, pending, lengths)


def _index_pairs(payload: bytes, first: int, n: int) -> Iterator[tuple[int, int]]:
    tokens = _INDEX_TOKEN.finditer(payload, 0, first)
    for _ in range(n):
        number = next(tokens, None)
        offset = next(tokens, None)
        if not number or not offset:
            raise invalid_pdf("Неполный индекс ObjStm")
        yield parse_uint(number[0]), parse_uint(offset[0])
    if next(tokens, None):
        raise invalid_pdf("Лишние данные в индексе ObjStm")


def _index(payload: bytes, entries: Entries) -> dict[int, int]:
    n = parse_uint(entries.get(b"/N", b""))
    first = parse_uint(entries.get(b"/First", b""))
    if first > len(payload) or (n == 0 and payload.strip(WS)):
        raise invalid_pdf("Некорректный заголовок ObjStm")
    offsets: dict[int, int] = {}
    previous = -1
    for num, off in _index_pairs(payload, first, n):
        if num in offsets or not previous < off < len(payload) - first:
            raise invalid_pdf("Некорректная граница объекта ObjStm")
        if not offsets and off != 0:
            raise invalid_pdf("Пропуск в начале ObjStm")
        offsets[num] = first + off
        previous = off
    return offsets


def _packed(payload: bytes, entries: Entries, scan: PdfScan) -> set[int]:
    """Проверяет весь индекс до разбора первого объекта."""
    offsets = _index(payload, entries)
    end = len(payload)
    for number, start in reversed(offsets.items()):
        body = payload[start:end]
        _, pos = read_value(body, 0, (number, 0), scan)
        if skip(body, pos) != len(body):
            raise invalid_pdf("Лишние данные или вложенный поток в ObjStm")
        end = start
    return set(offsets)


def _is_object_stream(entries: Entries) -> bool:
    kind = entries.get(b"/Type")
    if kind is not None and (not isinstance(kind, bytes) or not kind.startswith(b"/")):
        raise invalid_pdf("Косвенный или некорректный тип потока PDF")
    return kind == b"/ObjStm" or {b"/N", b"/First"} <= entries.keys()


def _objects(data: bytes, settings: AttachmentSettings) -> PdfScan:
    """Проверяет обычные и упакованные объекты с общим бюджетом FlateDecode."""
    scan = PdfScan(settings.max_pdf_pages)
    remaining = settings.max_pdf_objstm_bytes
    state = XrefState()
    visible: Offsets = set()
    parsed_objstm: dict[int, set[int]] = {}
    for number, entries, raw in _sections(data, scan, state, visible):
        if entries.get(b"/Type") == b"/XRef":
            remaining = parse_xref_stream(entries, raw, remaining, state)
        elif _is_object_stream(entries):
            if entries.keys() & {b"/DecodeParms", b"/DP"}:
                raise invalid_pdf("Недопустимые параметры ObjStm")
            payload, remaining = decode_stream(entries, raw, remaining)
            parsed_objstm[number] = _packed(payload, entries, scan)
    if not state.required <= visible:
        raise invalid_pdf("Ссылка вне границ объекта PDF")
    if not (state.startxref_targets | state.prev_targets) <= state.xref_offsets:
        raise invalid_pdf("Ссылка вне границ xref PDF")
    for number, objects in state.stm_refs.items():
        if number not in parsed_objstm or not objects <= parsed_objstm[number]:
            raise invalid_pdf("Не найдены объекты ObjStm из xref PDF")
    scan.check_actions()
    return scan


def inspect_pdf_bytes(data: bytes, settings: AttachmentSettings) -> PdfInfo:
    """Проверяет структуру, действия и бюджеты PDF без выполнения содержимого."""
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-_EOF_WINDOW:]:
        raise invalid_pdf("Отсутствует заголовок или конец PDF")
    if len(data) > settings.max_document_bytes:
        raise make_attachment_error(
            "attachment_payload_too_large", "Превышен размер PDF"
        )
    scan = _objects(data, settings)
    if not scan.pages:
        raise invalid_pdf("Не найдены страницы PDF")
    return PdfInfo(
        len(data),
        scan.pages,
        estimate_pdf_tokens(scan.pages, settings),
        scan.hyperlinks,
    )
