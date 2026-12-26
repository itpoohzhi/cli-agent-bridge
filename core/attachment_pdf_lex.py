"""Лексика PDF, ограниченный разбор одного значения и проверка ссылок действий."""

from __future__ import annotations

import re
import sys
from collections import deque
from dataclasses import dataclass, field

from core.attachment_contract import AttachmentError, make_attachment_error

WS = b"\x00\t\n\x0c\r "
SPACE = b"[" + WS + b"]"
SEP = rb"(?:" + SPACE + rb"++|%[^\r\n]*+)++"
_DELIMITERS = WS + rb"()<>\[\]{}/%"
END = rb"(?=[" + _DELIMITERS + rb"]|\Z)"
_PAIR = rb"(\d++)" + SEP + rb"(\d++)" + SEP
HEADER = re.compile(_PAIR + rb"obj" + END)
_REF = re.compile(_PAIR + rb"R" + END)
# В произвольных данных потока % не начинает комментарий. Поиск по пробелам
# не сканирует один и тот же хвост строки повторно для каждого числа.
_GAP_BYTES = SPACE + rb"++"
_OVERLAP = re.compile(
    rb"(?<!\d)\d++"
    + _GAP_BYTES
    + rb"\d++"
    + _GAP_BYTES
    + rb"obj"
    + END
    + rb"|\bstartxref"
    + _GAP_BYTES
    + rb"\d++"
    + _GAP_BYTES
    + rb"%%EOF"
)
# При неудаче тоже потребляем уже прочитанные комментарии, чтобы finditer
# не начинал проверку заново на каждом слове endobj внутри комментария.
_AFTER_OBJECT = re.compile(
    rb"\bendobj"
    + SEP
    + rb"(?:\d++"
    + SEP
    + rb"(?:\d++"
    + SEP
    + rb"(obj)"
    + END
    + rb")?)?"
)
_PAREN = re.compile(rb"\\[\s\S]|[()]")
_GAP = re.compile(SEP)
_NAME = re.compile(rb"/[^" + _DELIMITERS + rb"]*+")
_HEX = re.compile(rb"<[\da-fA-F" + WS + rb"]*+>")
_TOKEN = re.compile(
    rb"<<|>>|\[|\]|(?:true|false|null|[+-]?(?:\d++\.?\d*+|\.\d++))" + END
)
_FORBIDDEN = frozenset(
    b"/Encrypt /JavaScript /JS /Launch /GoToR /GoToE /OpenAction /AA /SubmitForm "
    b"/ImportData /RichMediaExecute /Rendition /Sound /Movie /Named".split()
)
_ACTION_KEYS = (b"/A", b"/Next", b"/NA", b"/PA")
_MAX_DEPTH = 64
_MAX_TOKENS = 4096
_LIMIT = "Превышена глубина или размер структуры PDF"

ObjRef = tuple[int, int]
Value = bytes | ObjRef
Entries = dict[bytes, Value]
# True — прямое действие, номер — возможная косвенная цель, False — прочие значения.
_Context = bool | ObjRef
_Stack = list[tuple[bytes, list[Value], _Context]]


def _invalid(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def _uint(value: Value) -> int:
    if not isinstance(value, bytes) or not value.isdigit():
        raise _invalid("Некорректная длина потока или запись xref PDF")
    digits = value.lstrip(b"0") or b"0"
    if len(digits) > len(str(sys.maxsize)):
        raise _invalid("Слишком большое число в заголовке потока или xref PDF")
    return int(digits)


def skip(data: bytes, pos: int) -> int:
    gap = _GAP.match(data, pos)
    return gap.end() if gap else pos


def has_overlap(data: bytes, start: int, stop: int) -> bool:
    if _OVERLAP.search(data, start, stop):
        return True
    return any(match[1] for match in _AFTER_OBJECT.finditer(data, start, stop))


def _literal_end(data: bytes, start: int) -> int:
    """Слова endobj и startxref в тексте сами по себе не задают границу."""
    depth = 1
    for token in _PAREN.finditer(data, start):
        if token[0] == b"(":
            depth += 1
        elif token[0] == b")":
            depth -= 1
            if not depth:
                if has_overlap(data, start, token.start()):
                    raise _invalid("Строка пересекает границу объекта PDF")
                return token.end()
    raise _invalid("Незакрытая строка PDF")


def _decode_pdf_name(name: bytes) -> bytes:
    if b"#" not in name:
        return name
    decoded = bytearray()
    pos = 0
    while (mark := name.find(b"#", pos)) >= 0:
        decoded.extend(name[pos:mark])
        pair = name[mark + 1 : mark + 3]
        if not re.fullmatch(rb"[\da-fA-F]{2}", pair) or pair == b"00":
            raise _invalid("Некорректное экранирование имени PDF")
        decoded.append(int(pair, 16))
        pos = mark + 3
    decoded.extend(name[pos:])
    return bytes(decoded)


@dataclass(slots=True)
class PdfScan:
    """Состояние общего обхода обычных и упакованных объектов."""

    max_pages: int
    pages: int = 0
    hyperlinks: bool = False
    roots: set[ObjRef] = field(default_factory=set)
    links_to: dict[ObjRef, set[ObjRef]] = field(default_factory=dict)
    bad_actions: set[ObjRef] = field(default_factory=set)

    def dictionary(self, entries: Entries, context: _Context) -> None:
        if entries.get(b"/Type") == b"/Page":
            self.pages += 1
            if self.pages > self.max_pages:
                raise make_attachment_error(
                    "attachment_payload_too_large", "Слишком много страниц PDF"
                )
        if entries.get(b"/S") not in (None, b"/URI", b"/GoTo"):
            if context is True or entries.get(b"/Type") == b"/Action":
                raise _invalid("Недопустимое действие PDF")
            if isinstance(context, tuple):
                self.bad_actions.add(context)

    def reference(self, context: _Context, target: ObjRef) -> None:
        if context is True:
            self.roots.add(target)
        elif isinstance(context, tuple):
            self.links_to.setdefault(context, set()).add(target)

    def check_actions(self) -> None:
        queue = deque(self.roots)
        while queue:
            ref = queue.popleft()
            if ref in self.bad_actions:
                raise _invalid("Недопустимое косвенное действие PDF")
            for target in self.links_to.get(ref, ()):
                if target not in self.roots:
                    self.roots.add(target)
                    queue.append(target)


def _token(data: bytes, pos: int, scan: PdfScan) -> tuple[Value, int]:
    if match := _NAME.match(data, pos):
        name = _decode_pdf_name(match[0])
        if name in _FORBIDDEN:
            raise _invalid("Шифрование или активное действие в PDF")
        if name == b"/URI":
            scan.hyperlinks = True
        return name, match.end()
    if match := _REF.match(data, pos):
        return (_uint(match[1]), _uint(match[2])), match.end()
    if data.startswith(b"(", pos):
        return b"()", _literal_end(data, pos + 1)
    if match := _HEX.match(data, pos):
        return b"<>", match.end()
    if match := _TOKEN.match(data, pos):
        return match[0], match.end()
    raise _invalid("Некорректный токен потока или объекта PDF")


def _dictionary(items: list[Value]) -> Entries:
    entries: Entries = {}
    if len(items) % 2:
        raise _invalid("Неполный словарь потока PDF")
    for key, value in zip(items[::2], items[1::2]):
        if not isinstance(key, bytes) or not key.startswith(b"/") or key in entries:
            raise _invalid("Некорректный или повторный ключ словаря потока PDF")
        entries[key] = value
    return entries


def _context(stack: _Stack, ref: ObjRef | None) -> _Context:
    if not stack:
        return ref if ref is not None else False
    opening, items, context = stack[-1]
    if opening == b"[":
        return context
    return len(items) % 2 == 1 and items[-1] in _ACTION_KEYS


def _close(stack: _Stack, token: Value, scan: PdfScan) -> bytes | Entries:
    if not stack:
        raise _invalid("Лишняя скобка PDF")
    opening, items, context = stack.pop()
    if (opening == b"<<") != (token == b">>"):
        raise _invalid("Несогласованные скобки PDF")
    if opening == b"[":
        return b"[/FlateDecode]" if items == [b"/FlateDecode"] else b"[]"
    entries = _dictionary(items)
    scan.dictionary(entries, context)
    return b"<<>>" if stack else entries


def read_value(
    data: bytes, pos: int, ref: ObjRef | None, scan: PdfScan
) -> tuple[Entries | Value, int]:
    """Ровно одно значение. Вложенные словари проверяются до свёртки."""
    stack: _Stack = []
    for _ in range(_MAX_TOKENS):
        token, pos = _token(data, skip(data, pos), scan)
        context = _context(stack, ref)
        if token in (b"<<", b"["):
            if len(stack) >= _MAX_DEPTH:
                raise _invalid(_LIMIT)
            stack.append((token, [], context))
            continue
        if token in (b">>", b"]"):
            result = _close(stack, token, scan)
            if isinstance(result, dict):
                return result, pos
            token = result
        elif isinstance(token, tuple):
            scan.reference(context, token)
        if not stack:
            return token, pos
        stack[-1][1].append(token)
    raise _invalid(_LIMIT)


Offsets = set[tuple[int, ObjRef]]
_SUBSECTION = re.compile(SEP + rb"(\d++)" + SEP + rb"(\d++)")
_TRAILER = re.compile(SEP + rb"trailer" + END)
_ENTRY = re.compile(SEP + rb"(\d{10})" + SEP + rb"(\d{5})" + SEP + rb"([nf])" + END)
_START = re.compile(rb"startxref" + SEP + rb"\d++" + END)
_XREF = re.compile(rb"xref" + END)
_DICT = re.compile(rb"trailer" + END)


def _xref(data: bytes, pos: int, required: Offsets) -> int:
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
                required.add((_uint(entry[1]), (number, _uint(entry[2]))))
    if not _TRAILER.match(data, pos):
        raise _invalid("Некорректная таблица xref PDF")
    return pos


def read_control(data: bytes, pos: int, required: Offsets, scan: PdfScan) -> int:
    if token := _XREF.match(data, pos):
        return _xref(data, token.end(), required)
    if token := _START.match(data, pos):
        return token.end()
    if token := _DICT.match(data, pos):
        value, pos = read_value(data, token.end(), None, scan)
        if isinstance(value, dict):
            return pos
    raise _invalid("Некорректная граница объекта PDF")
