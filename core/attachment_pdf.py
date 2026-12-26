"""Структурная проверка PDF и ограниченная распаковка потоков объектов в памяти."""

from __future__ import annotations

import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass

from core.attachment_contract import AttachmentSettings, make_attachment_error
from core.attachment_pdf_lex import (
    END,
    HEADER,
    SEP,
    WS,
    Entries,
    ObjRef,
    Offsets,
    PdfScan,
    Value,
    _invalid,
    _uint,
    has_overlap,
    read_control,
    read_value,
    skip,
)

__all__ = ("PdfInfo", "estimate_pdf_tokens", "inspect_pdf_bytes")

_EOF_WINDOW = 4096
_STREAM = re.compile(rb"stream[\x00\t\x0c ]*+(?:\r\n?|\n)")
_END_STREAM = re.compile(rb"endstream" + SEP + rb"(endobj" + END + rb")?")
_END_OBJ = re.compile(rb"endobj" + END)
_INDEX_TOKEN = re.compile(b"[^" + WS + b"]++")
_Lengths = dict[ObjRef, bytes | None]
_Pending = list[tuple[int, int, Entries]]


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
    for candidate in _END_STREAM.finditer(data, start, limit):
        if candidate[1]:
            return candidate.end()
    return None


def _stream(data: bytes, start: int, length: bytes) -> tuple[memoryview, int]:
    stop = start + _uint(length)
    if stop > len(data):
        raise _invalid("Длина потока выходит за границу PDF")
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
        raise _invalid("Некорректная граница потока PDF")
    return memoryview(data)[start:stop], end.end()


def _read_stream(
    data: bytes, pos: int, entries: Entries, pending: _Pending
) -> tuple[memoryview | None, int]:
    if not (stream := _STREAM.match(data, pos)):
        raise _invalid("Некорректный заголовок потока PDF")
    start = stream.end()
    length = entries.get(b"/Length", b"")
    if isinstance(length, bytes):
        return _stream(data, start, length)
    # Предварительная граница нужна лишь для поиска следующих объектов.
    # До проверки точной длины данные потока не выдаются.
    boundary = _boundary(data, start, len(data))
    if boundary is None:
        raise _invalid("Не найден конец потока PDF")
    pending.append((start, boundary, entries))
    return None, boundary


def _record_length(lengths: _Lengths, ref: ObjRef, value: Entries | Value) -> None:
    if ref in lengths or not isinstance(value, bytes) or not value.isdigit():
        lengths[ref] = None
    else:
        lengths[ref] = value


def _resolve_streams(
    data: bytes, pending: _Pending, lengths: _Lengths
) -> Iterator[tuple[Entries, memoryview]]:
    for start, expected, entries in pending:
        ref = entries[b"/Length"]
        if not isinstance(ref, tuple) or (length := lengths.get(ref)) is None:
            raise _invalid("Не найдена однозначная длина потока PDF")
        raw, pos = _stream(data, start, length)
        if pos != expected:
            raise _invalid("Неоднозначная граница потока PDF")
        yield entries, raw


def _sections(data: bytes, scan: PdfScan) -> Iterator[tuple[Entries, memoryview]]:
    """Косвенные длины сверяются только с разобранными объектами, включая будущие."""
    visible: Offsets = set()
    required: Offsets = set()
    lengths: _Lengths = {}
    pending: _Pending = []
    pos = skip(data, 0)
    while pos < len(data):
        if not (header := HEADER.match(data, pos)):
            pos = skip(data, read_control(data, pos, required, scan))
            continue
        ref = (_uint(header[1]), _uint(header[2]))
        visible.add((pos, ref))
        value, pos = read_value(data, header.end(), ref, scan)
        pos = skip(data, pos)
        _record_length(lengths, ref, value)
        if end := _END_OBJ.match(data, pos):
            pos = end.end()
        elif isinstance(value, dict):
            raw, pos = _read_stream(data, pos, value, pending)
            if raw is not None:
                yield value, raw
        else:
            raise _invalid("Некорректный заголовок потока или объекта PDF")
        pos = skip(data, pos)
    if not required <= visible:
        raise _invalid("Ссылка вне границ объекта PDF")
    yield from _resolve_streams(data, pending, lengths)


def _inflate(raw: memoryview, remaining: int) -> bytes:
    """Читает максимум один лишний байт для обнаружения превышения общего лимита."""
    if remaining < 0:
        raise make_attachment_error("attachment_zip_bomb", "Недопустимый лимит ObjStm")
    decoder = zlib.decompressobj()
    try:
        payload = decoder.decompress(raw, max_length=remaining + 1)
    except (zlib.error, OverflowError) as error:
        raise _invalid("Повреждённый FlateDecode в PDF") from error
    if len(payload) > remaining:
        raise make_attachment_error(
            "attachment_zip_bomb", "Превышен лимит распаковки ObjStm"
        )
    if not decoder.eof or decoder.unused_data.strip():
        raise _invalid("Неполный поток ObjStm или лишние данные")
    return payload


def _index_pairs(payload: bytes, first: int, n: int) -> Iterator[tuple[int, int]]:
    tokens = _INDEX_TOKEN.finditer(payload, 0, first)
    for _ in range(n):
        number = next(tokens, None)
        offset = next(tokens, None)
        if not number or not offset:
            raise _invalid("Неполный индекс ObjStm")
        yield _uint(number[0]), _uint(offset[0])
    if next(tokens, None):
        raise _invalid("Лишние данные в индексе ObjStm")


def _index(payload: bytes, entries: Entries) -> dict[int, int]:
    n = _uint(entries.get(b"/N", b""))
    first = _uint(entries.get(b"/First", b""))
    if first > len(payload) or (n == 0 and payload.strip(WS)):
        raise _invalid("Некорректный заголовок ObjStm")
    offsets: dict[int, int] = {}
    previous = -1
    for num, off in _index_pairs(payload, first, n):
        if num in offsets or not previous < off < len(payload) - first:
            raise _invalid("Некорректная граница объекта ObjStm")
        if not offsets and off != 0:
            raise _invalid("Пропуск в начале ObjStm")
        offsets[num] = first + off
        previous = off
    return offsets


def _packed(payload: bytes, entries: Entries, scan: PdfScan) -> None:
    """Проверяет весь индекс до разбора первого объекта."""
    offsets = _index(payload, entries)
    end = len(payload)
    for number, start in reversed(offsets.items()):
        body = payload[start:end]
        _, pos = read_value(body, 0, (number, 0), scan)
        if skip(body, pos) != len(body):
            raise _invalid("Лишние данные или вложенный поток в ObjStm")
        end = start


def _is_object_stream(entries: Entries) -> bool:
    kind = entries.get(b"/Type")
    if kind is not None and (not isinstance(kind, bytes) or not kind.startswith(b"/")):
        raise _invalid("Косвенный или некорректный тип потока PDF")
    if kind == b"/XRef":
        raise _invalid("Неподдерживаемый поток xref PDF")
    return kind == b"/ObjStm" or {b"/N", b"/First"} <= entries.keys()


def _objects(data: bytes, settings: AttachmentSettings) -> PdfScan:
    """Проверяет обычные и упакованные объекты с общим бюджетом FlateDecode."""
    scan = PdfScan(settings.max_pdf_pages)
    remaining = settings.max_pdf_objstm_bytes
    for entries, raw in _sections(data, scan):
        if not _is_object_stream(entries):
            continue
        if entries.keys() & {b"/DecodeParms", b"/DP"}:
            raise _invalid("Недопустимые параметры ObjStm")
        if entries.get(b"/Filter") in (b"/FlateDecode", b"[/FlateDecode]"):
            payload = _inflate(raw, remaining)
            remaining -= len(payload)
        elif b"/Filter" in entries:
            raise _invalid("Неподдерживаемый фильтр ObjStm")
        else:
            payload = bytes(raw)
        _packed(payload, entries, scan)
    scan.check_actions()
    return scan


def inspect_pdf_bytes(data: bytes, settings: AttachmentSettings) -> PdfInfo:
    """Проверяет структуру, действия и бюджеты PDF без выполнения содержимого."""
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-_EOF_WINDOW:]:
        raise _invalid("Отсутствует заголовок или конец PDF")
    if len(data) > settings.max_document_bytes:
        raise make_attachment_error(
            "attachment_payload_too_large", "Превышен размер PDF"
        )
    scan = _objects(data, settings)
    if not scan.pages:
        raise _invalid("Не найдены страницы PDF")
    return PdfInfo(
        len(data),
        scan.pages,
        estimate_pdf_tokens(scan.pages, settings),
        scan.hyperlinks,
    )
