"""Структурная проверка PDF и ограниченная распаковка потоков объектов в памяти."""

from __future__ import annotations

import re
import sys
import zlib
from collections.abc import Iterator
from dataclasses import dataclass

from core.attachment_contract import AttachmentError, AttachmentSettings, make_attachment_error

__all__ = ("PdfInfo", "estimate_pdf_tokens", "inspect_pdf_bytes")

_EOF_WINDOW = 4096
_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_NAME_END = rb"(?=[\x00\s()<>\[\]{}/%]|\Z)"
_FORBIDDEN = re.compile(
    rb"/(?:Encrypt|JavaScript|JS|Launch|GoToR|GoToE|OpenAction|AA|SubmitForm|ImportData|"
    rb"RichMediaExecute|Rendition|Sound|Movie|Named)" + _NAME_END
)
_URI = re.compile(rb"/URI" + _NAME_END)
_HEADER = rb"(?<!\S)(\d+)\s+(\d+)\s+obj" + _NAME_END
_INTEGER = re.compile(_HEADER + rb"\s+(\d+)\s+endobj" + _NAME_END)
_SPECIAL = re.compile(
    rb"%[^\r\n]*|\(|#[0-9a-fA-F]{2}|(?<=[>\s])(?:endobj\b|xref\b|stream[ \t]*(?:\r\n?|\n))|" + _HEADER
)
_PAREN = re.compile(rb"\\[\s\S]|[()]")
_BOUNDARY = re.compile(rb"\b(?:endobj|startxref)\b")
_END_STREAM = re.compile(rb"(?:\r\n?|\n)?endstream\s+endobj" + _NAME_END)
_OVERLAP = re.compile(rb"\bendstream\s+endobj\b|\bstartxref\b|(?<!\S)\d+\s+\d+\s+obj\b")
_TOKEN = re.compile(
    rb"<<|>>|\[\]|\[|\]|\(\)|<[\da-fA-F\s]*>|(\d+\s+\d+)\s+(R|obj)" + _NAME_END
    + rb"|/?[^\s()<>\[\]/%]+|[^\s]"
)
_SUBSECTION = re.compile(rb"\s+(\d+)\s+(\d+)")
_TRAILER = re.compile(rb"\s+trailer\b")
_ENTRY = re.compile(rb"\s+(\d{10})\s+(\d{5})\s+([nf])\b")
_Offsets = set[tuple[int, bytes]]
_Stack = list[tuple[bytes, list[bytes], bool]]
_Lengths = dict[bytes, tuple[int, bytes] | None]
_Actions = tuple[set[bytes], set[bytes]]  # Ссылки на действия и объекты с недопустимым /S.
_Entries = dict[bytes, bytes]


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
                if _BOUNDARY.search(data, start, token.start()):
                    raise _invalid("Строка пересекает границу объекта PDF")
                return token.end()
    raise _invalid("Незакрытая строка PDF")


def _uint(value: bytes) -> int:
    if not value.isdigit():
        raise _invalid("Некорректная длина потока или запись xref PDF")
    digits = value.lstrip(b"0") or b"0"
    if len(digits) > len(str(sys.maxsize)):
        raise _invalid("Слишком большое число в заголовке потока или xref PDF")
    return int(digits)


def _xref(data: bytes, pos: int, required: _Offsets) -> int:
    """Сверка с видимыми заголовками отложена до конца файла (линеаризация)."""
    while section := _SUBSECTION.match(data, pos):
        pos = section.end()
        first = _uint(section[1])
        for number in range(first, first + _uint(section[2])):
            entry = _ENTRY.match(data, pos)
            if not entry:
                raise _invalid("Некорректная запись xref PDF")
            pos = entry.end()
            if entry[3] == b"n":
                ref = b"%d %d" % (number, int(entry[2]))
                required.add((int(entry[1]), ref))
    if not _TRAILER.match(data, pos):
        raise _invalid("Некорректная таблица xref PDF")
    return pos


def _dictionary(items: list[bytes], action: bool, ref: bytes, actions: _Actions) -> _Entries:
    entries = dict(zip(items[::2], items[1::2]))
    if len(entries) * 2 != len(items) or not all(key.startswith(b"/") for key in entries):
        raise _invalid("Неполный словарь потока или повторный ключ PDF")
    if entries.get(b"/S") not in (None, b"/URI", b"/GoTo"):
        if action or entries.get(b"/Type") == b"/Action":
            raise _invalid("Недопустимое действие PDF")
        actions[1].add(ref)
    return entries


def _close(stack: _Stack, token: bytes, ref: bytes, actions: _Actions) -> tuple[bytes, _Entries]:
    if not stack:
        raise _invalid("Лишняя скобка PDF")
    opening, items, action = stack.pop()
    if (opening == b"<<") != (token == b">>"):
        raise _invalid("Несогласованные скобки PDF")
    if opening == b"[":
        return (b"[/FlateDecode]" if items == [b"/FlateDecode"] else b"[]"), {}
    return b"<<>>", _dictionary(items, action, ref if not stack else b"", actions)


def _top_level_dict_entries(header: bytes, actions: _Actions) -> _Entries:
    """Сворачивает вложенные значения, оставляя ключи только текущего словаря."""
    stack: _Stack = []
    entries: _Entries = {}
    ref = b""
    for match in _TOKEN.finditer(header):
        token = match[0]
        if match[2] == b"obj":
            ref = b" ".join(match[1].split())
        elif match[2] == b"R":
            target = b" ".join(match[1].split())
            if _action_context(stack):
                actions[0].add(target)
            token = target + b" R"
        elif token in (b"<<", b"["):
            stack.append((token, [], _action_context(stack)))
            continue
        elif token in (b">>", b"]"):
            token, entries = _close(stack, token, ref, actions)
        if stack:
            stack[-1][1].append(token)
    if stack:
        raise _invalid("Незакрытый словарь потока или объекта PDF")
    return entries if header.rstrip().endswith(b">>") else {}


def _action_context(stack: _Stack) -> bool:
    if not stack:
        return False
    opening, items, action = stack[-1]
    return action if opening == b"[" else len(items) % 2 == 1 and items[-1] in (b"/A", b"/Next")


def _stream(
    data: bytes, start: int, length: bytes, lengths: _Lengths, required: _Offsets
) -> tuple[memoryview, int]:
    if length.endswith(b" R"):
        ref = length[:-2]
        if (candidate := lengths.get(ref)) is None:
            raise _invalid("Не найдена длина потока PDF")
        offset, length = candidate
        required.add((offset, ref))
    size = _uint(length)
    if size > len(data) - start:
        raise _invalid("Длина потока выходит за границу PDF")
    end = _END_STREAM.match(data, start + size)
    if not end or _OVERLAP.search(data, start, start + size):
        raise _invalid("Некорректная граница потока PDF")
    return memoryview(data)[start : start + size], end.end()


def _sections(data: bytes, actions: _Actions, lengths: _Lengths) -> Iterator[tuple[bytes, _Entries, memoryview | None]]:
    """Длина из предварительного прохода действительна только для видимого объекта."""
    visible: _Offsets = set()
    required: _Offsets = set()
    syntax = bytearray()
    pos = 0
    while match := _SPECIAL.search(data, pos):
        syntax.extend(data[pos : match.start()])
        pos = match.end()
        token = match[0]
        if match[1]:
            visible.add((match.start(), match[1] + b" " + match[2]))
            syntax.extend(token)
        elif token == b"xref":
            pos = _xref(data, pos, required)
        elif token.startswith(b"%"):
            syntax.extend(b" ")
        elif token == b"(":
            pos = _literal_end(data, pos)
            syntax.extend(b"()")
        elif token.startswith(b"#"):
            value = bytes.fromhex(token[1:].decode("ascii"))
            syntax.extend(value if value.isalpha() else token)
        else:
            header = bytes(syntax).replace(b"\0", b" ")
            syntax.clear()
            entries = _top_level_dict_entries(header, actions)
            raw = None
            if token != b"endobj":
                raw, pos = _stream(data, pos, entries.get(b"/Length", b""), lengths, required)
            yield header, entries, raw
    if not required <= visible:
        raise _invalid("Ссылка вне границ объекта PDF")
    syntax.extend(data[pos:])
    tail = bytes(syntax).replace(b"\0", b" ")
    yield tail, _top_level_dict_entries(tail, actions), None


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


def _packed(payload: bytes, entries: _Entries, actions: _Actions) -> Iterator[bytes]:
    """Восстанавливает номера объектов для косвенных ссылок /A и /Next."""
    first = _uint(entries.get(b"/First", b"0"))
    index = payload[:first].split() or [b"0", b"0"]
    if len(index) % 2 or not all(item.isdigit() for item in index):
        raise _invalid("Некорректный индекс ObjStm")
    end = len(payload)
    while index:
        start = first + _uint(index.pop())
        number = index.pop()
        if start >= end:
            raise _invalid("Некорректная граница объекта ObjStm")
        for obj, _, nested in _sections(number + b" 0 obj\n" + payload[start:end], actions, {}):
            if nested is not None:
                raise _invalid("Вложенный поток в ObjStm")
            yield obj
        end = start
    if end != first:
        raise _invalid("Неполный индекс ObjStm")


def _objects(data: bytes, remaining: int) -> Iterator[bytes]:
    """Отдаёт обычные и упакованные объекты, расходуя единый бюджет FlateDecode."""
    actions: _Actions = (set(), set())
    lengths: _Lengths = {}
    for match in _INTEGER.finditer(data):
        ref = match[1] + b" " + match[2]
        lengths[ref] = None if ref in lengths else (match.start(), match[3])
    for syntax, entries, raw in _sections(data, actions, lengths):
        yield syntax
        if raw is None or entries.get(b"/Type") != b"/ObjStm":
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
        yield from _packed(payload, entries, actions)
    if not actions[0].isdisjoint(actions[1]):
        raise _invalid("Недопустимое косвенное действие PDF")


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
