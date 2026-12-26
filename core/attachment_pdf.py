"""Структурная проверка PDF и ограниченная распаковка потоков объектов в памяти."""

from __future__ import annotations

import re
import zlib
from collections.abc import Iterator
from dataclasses import dataclass

from core.attachment_contract import AttachmentError, AttachmentSettings, make_attachment_error

__all__ = ("PdfInfo", "estimate_pdf_tokens", "inspect_pdf_bytes")

_EOF_WINDOW = 4096
_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_NAME_END = rb"(?=[\x00\s()<>\[\]{}/%]|\Z)"
_FORBIDDEN = re.compile(rb"/(?:Encrypt|JavaScript|JS|Launch|GoToR|OpenAction|AA)" + _NAME_END)
_URI = re.compile(rb"/URI" + _NAME_END)
_OBJSTM = re.compile(rb"/ObjStm" + _NAME_END)
_FILTER = re.compile(rb"/Filter" + _NAME_END)
_FLATE = re.compile(rb"/Filter\s*(?:/FlateDecode" + _NAME_END + rb"|\[\s*/FlateDecode\s*\])")
_SPECIAL = re.compile(
    rb"%[^\r\n]*|\(|#[0-9a-fA-F]{2}|(?<=[>\s])(?:endobj\b|stream[ \t]*(?:\r\n?|\n))"
)
_PAREN = re.compile(rb"\\[\s\S]|[()]")
_LENGTH = re.compile(rb"/Length\s+(\d+)\b(?!\s+\d+\s+R\b)")
_END_STREAM = re.compile(rb"(?:\r\n?|\n)?endstream\b")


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


def _invalid(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def _literal_end(data: bytes, start: int) -> int:
    """Пропускает строку со вложенными и экранированными скобками."""
    depth = 1
    for token in _PAREN.finditer(data, start):
        if token[0] == b"(":
            depth += 1
        elif token[0] == b")":
            depth -= 1
            if not depth:
                return token.end()
    raise _invalid("Незакрытая строка PDF")


def _stream(data: bytes, start: int, header: bytes) -> tuple[memoryview, int]:
    """При косвенной длине ищет терминатор, при прямой сверяет границу."""
    if not header.rstrip().endswith(b">>"):
        raise _invalid("Отсутствует словарь потока PDF")
    length = _LENGTH.search(header)
    if length is None:
        end = _END_STREAM.search(data, start)
    else:
        try:
            size = int(length[1])
        except ValueError as error:
            raise _invalid("Некорректная длина потока PDF") from error
        if size > len(data) - start:
            raise _invalid("Длина потока выходит за границу PDF")
        end = _END_STREAM.match(data, start + size)
    if end is None:
        raise _invalid("Некорректная граница потока PDF")
    return memoryview(data)[start : end.start()], end.end()


def _sections(data: bytes) -> Iterator[tuple[bytes, memoryview | None]]:
    """Отделяет синтаксис объектов от строк, комментариев и бинарных потоков."""
    syntax = bytearray()
    pos = 0
    while match := _SPECIAL.search(data, pos):
        syntax.extend(data[pos : match.start()])
        pos = match.end()
        token = match[0]
        if token.startswith(b"%"):
            syntax.extend(b" ")
        elif token == b"(":
            pos = _literal_end(data, pos)
            syntax.extend(b"()")
        elif token.startswith(b"#"):
            # Имена PDF допускают шестнадцатеричную запись букв, например /J#53.
            value = bytes.fromhex(token[1:].decode("ascii"))
            syntax.extend(value if value.isalpha() else token)
        elif token == b"endobj":
            yield bytes(syntax), None
            syntax.clear()
        else:
            header = bytes(syntax)
            syntax.clear()
            raw, pos = _stream(data, pos, header)
            yield header, raw
    syntax.extend(data[pos:])
    yield bytes(syntax), None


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
        raise make_attachment_error("attachment_zip_bomb", "Превышен лимит распаковки ObjStm")
    if not decoder.eof or decoder.unused_data.strip():
        raise _invalid("Неполный поток ObjStm или лишние данные")
    return payload


def _objects(data: bytes, remaining: int) -> Iterator[bytes]:
    """Отдаёт обычные и упакованные объекты, расходуя единый бюджет FlateDecode."""
    for syntax, raw in _sections(data):
        yield syntax
        if raw is None or not _OBJSTM.search(syntax):
            continue
        if _FLATE.search(syntax):
            payload = _inflate(raw, remaining)
            remaining -= len(payload)
        elif _FILTER.search(syntax):
            raise _invalid("Неподдерживаемый фильтр ObjStm")
        else:
            payload = bytes(raw)
        for obj, nested in _sections(payload):
            if nested is not None:
                raise _invalid("Вложенный поток в ObjStm")
            yield obj


def inspect_pdf_bytes(data: bytes, settings: AttachmentSettings) -> PdfInfo:
    """Проверяет структуру, действия и бюджеты PDF без выполнения содержимого."""
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-_EOF_WINDOW:]:
        raise _invalid("Отсутствует заголовок или конец PDF")
    if len(data) > settings.max_document_bytes:
        raise make_attachment_error("attachment_payload_too_large", "Превышен размер PDF")
    pages = 0
    hyperlinks = False
    for obj in _objects(data, settings.max_pdf_objstm_bytes):
        if _FORBIDDEN.search(obj):
            raise _invalid("Шифрование или активное действие в PDF")
        hyperlinks = hyperlinks or bool(_URI.search(obj))
        for _ in _PAGE.finditer(obj):
            pages += 1
            if pages > settings.max_pdf_pages:
                raise make_attachment_error(
                    "attachment_payload_too_large", "Слишком много страниц PDF"
                )
    if not pages:
        raise _invalid("Не найдены страницы PDF")
    return PdfInfo(len(data), pages, estimate_pdf_tokens(pages, settings), hyperlinks)
