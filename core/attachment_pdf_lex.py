from __future__ import annotations

import re
import sys
from collections import deque
from collections.abc import Iterator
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
_SPACE_SEP = re.compile(SPACE + rb"++")
_NUMBER = re.compile(rb"(?<!\d)\d++")
_OVERLAP = (_NUMBER, _NUMBER, re.compile(rb"obj" + END))
_AFTER_OBJECT = (re.compile(rb"\bendobj"), *_OVERLAP)
_EOF = (re.compile(rb"\bstartxref"), re.compile(rb"\d++" + SPACE + rb"++%%EOF"))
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
_DICT_KEYS = frozenset(
    b"/Type /S /Filter /DecodeParms /DP /Length /N /First /Size /W /Index /Prev "
    b"/XRefStm /Predictor /Columns /Colors /BitsPerComponent".split()
)
_MAX_DEPTH = 64  # >20x максимальной глубины 3 у CAB71 (Impress 26.2.4) и PDF-фикстур.
_MAX_DICT_KEYS = 4096  # >340x измеренного max_keys=12 в PDF LibreOffice Impress CAB71.
ObjRef = tuple[int, int]
_Context = bytes | ObjRef | None


@dataclass(slots=True)
class ArrayState:
    """Числовые массивы xref можно перечитать по границам без копии элементов."""

    data: bytes
    start: int
    stop: int = 0
    count: int = 0
    first_item: Value | None = None

    def add(self, item: Value) -> None:
        self.count += 1
        self.first_item = item if self.count == 1 else None

    @property
    def single_flate(self) -> bool:
        return self.first_item == b"/FlateDecode"


Value = bytes | ObjRef | ArrayState | dict[bytes, "Value"]
Entries = dict[bytes, Value]


@dataclass(slots=True)
class _Dictionary:
    entries: Entries = field(default_factory=dict)
    seen: set[bytes] = field(default_factory=set)
    key: bytes | None = None

    def add(self, item: Value) -> None:
        if self.key is not None:
            if self.key in _DICT_KEYS:
                self.entries[self.key] = item
            self.key = None
            return
        if not (isinstance(item, bytes) and item.startswith(b"/")) or item in self.seen:
            raise invalid_pdf("Некорректный или повторный ключ словаря потока PDF")
        if len(self.seen) >= _MAX_DICT_KEYS:
            raise invalid_pdf("Слишком много ключей в словаре PDF")
        self.seen.add(item)
        self.key = item


_Stack = list[tuple[_Dictionary | ArrayState, _Context]]


def invalid_pdf(message: str) -> AttachmentError:
    return make_attachment_error("attachment_invalid_structure", message)


def parse_uint(value: Value) -> int:
    if not isinstance(value, bytes) or not value.isdigit():
        raise invalid_pdf("Некорректная длина потока или запись xref PDF")
    digits = value.lstrip(b"0") or b"0"
    if len(digits) > len(str(sys.maxsize)) or int(digits) > sys.maxsize:
        raise invalid_pdf("Слишком большое число в заголовке потока или xref PDF")
    return int(digits)


def skip(data: bytes, pos: int) -> int:
    gap = _GAP.match(data, pos)
    return gap.end() if gap else pos


def _gaps(data: bytes, stop: int, matches: Iterator[re.Match[bytes]]) -> Iterator[int]:
    # Выдаём конец комментариев один раз, после всех кандидатов внутри них.
    pending = -1
    for match in matches:
        pos = match.end()
        if 0 <= pending <= pos:
            yield pending
            pending = -1
        if space := _SPACE_SEP.match(data, pos, stop):
            pos = space.end()
        if data.startswith(b"%", pos, stop):
            if pending < 0 and (gap := _GAP.match(data, pos, stop)):
                pending = gap.end()
        elif space and pos != pending:
            yield pos
    if pending >= 0:
        yield pending


def sequence(
    data: bytes, start: int, stop: int, tokens: tuple[re.Pattern[bytes], ...]
) -> Iterator[re.Match[bytes]]:
    if len(tokens) == 1:
        yield from tokens[0].finditer(data, start, stop)
        return
    for pos in _gaps(data, stop, sequence(data, start, stop, tokens[:-1])):
        if match := tokens[-1].match(data, pos, stop):
            yield match


def has_overlap(data: bytes, start: int, stop: int, *, literal: bool = False) -> bool:
    if data.find(b"%%EOF", start, stop) >= 0 and any(sequence(data, start, stop, _EOF)):
        return True
    obj = _AFTER_OBJECT if literal else _OVERLAP
    return data.find(b"obj", start, stop) >= 0 and any(sequence(data, start, stop, obj))


def _literal_end(data: bytes, start: int) -> int:
    """Слова endobj и startxref в тексте сами по себе не задают границу."""
    depth = 1
    for token in _PAREN.finditer(data, start):
        if token[0] == b"(":
            depth += 1
        elif token[0] == b")":
            depth -= 1
            if not depth:
                if has_overlap(data, start, token.start(), literal=True):
                    raise invalid_pdf("Строка пересекает границу объекта PDF")
                return token.end()
    raise invalid_pdf("Незакрытая строка PDF")


def _decode_pdf_name(name: bytes) -> bytes:
    if b"#" not in name:
        return name
    decoded = bytearray()
    pos = 0
    while (mark := name.find(b"#", pos)) >= 0:
        decoded.extend(name[pos:mark])
        pair = name[mark + 1 : mark + 3]
        if not re.fullmatch(rb"[\da-fA-F]{2}", pair) or pair == b"00":
            raise invalid_pdf("Некорректное экранирование имени PDF")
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
    automatic: set[ObjRef] = field(default_factory=set)
    uris: set[ObjRef] = field(default_factory=set)
    links_to: dict[ObjRef, set[ObjRef]] = field(default_factory=dict)
    bad_actions: set[ObjRef] = field(default_factory=set)

    def dictionary(self, entries: Entries, context: _Context) -> None:
        if entries.get(b"/Type") == b"/Page":
            self.pages += 1
            if self.pages > self.max_pages:
                raise make_attachment_error(
                    "attachment_payload_too_large", "Слишком много страниц PDF"
                )
        action = entries.get(b"/S")
        if action in (None, b"/GoTo"):
            return
        if isinstance(context, tuple):
            targets = self.uris if action == b"/URI" else self.bad_actions
            targets.add(context)
        self._action(entries, action, context)

    @staticmethod
    def _action(entries: Entries, action: Value, context: _Context) -> None:
        if action == b"/URI":
            if context != b"/A" and not isinstance(context, tuple):
                raise invalid_pdf("Автоматический переход по URI в PDF")
        elif isinstance(context, bytes) or entries.get(b"/Type") == b"/Action":
            raise invalid_pdf("Недопустимое действие PDF")

    def reference(self, context: _Context, target: ObjRef) -> None:
        if isinstance(context, tuple):
            self.links_to.setdefault(context, set()).add(target)
        elif context is not None:
            roots = self.roots if context == b"/A" else self.automatic
            roots.add(target)

    def check_actions(self) -> None:
        # Общая цель клика и автоматического перехода проверяется в обоих обходах.
        for roots in (self.roots, self.automatic):
            queue = deque(roots)
            while queue:
                ref = queue.popleft()
                if ref in self.bad_actions or (
                    roots is self.automatic and ref in self.uris
                ):
                    raise invalid_pdf("Недопустимое косвенное действие PDF")
                for target in self.links_to.get(ref, ()):
                    if target not in roots:
                        roots.add(target)
                        queue.append(target)


def _token(data: bytes, pos: int, scan: PdfScan) -> tuple[Value, int]:
    if match := _NAME.match(data, pos):
        name = _decode_pdf_name(match[0])
        if name in _FORBIDDEN:
            raise invalid_pdf("Шифрование или активное действие в PDF")
        if name == b"/URI":
            scan.hyperlinks = True
        return name, match.end()
    if match := _REF.match(data, pos):
        return (parse_uint(match[1]), parse_uint(match[2])), match.end()
    if data.startswith(b"(", pos):
        return b"()", _literal_end(data, pos + 1)
    if match := _HEX.match(data, pos):
        return b"<>", match.end()
    if match := _TOKEN.match(data, pos):
        return match[0], match.end()
    raise invalid_pdf("Некорректный токен потока или объекта PDF")


def _context(stack: _Stack, ref: ObjRef | None) -> _Context:
    if not stack:
        return ref
    frame, context = stack[-1]
    if isinstance(frame, ArrayState):
        return context
    return frame.key if frame.key in _ACTION_KEYS else None


def _close(stack: _Stack, token: Value, pos: int, scan: PdfScan) -> Value:
    if not stack:
        raise invalid_pdf("Лишняя скобка PDF")
    frame, context = stack.pop()
    if isinstance(frame, ArrayState):
        if token != b"]":
            raise invalid_pdf("Несогласованные скобки PDF")
        frame.stop = pos - 1
        return b"[/FlateDecode]" if frame.single_flate else frame
    if token != b">>" or frame.key is not None:
        raise invalid_pdf("Неполный словарь потока PDF")
    scan.dictionary(frame.entries, context)
    return frame.entries


def read_value(
    data: bytes, pos: int, ref: ObjRef | None, scan: PdfScan
) -> tuple[Value, int]:
    """Ровно одно значение. Вложенные словари проверяются до свёртки."""
    stack: _Stack = []
    while True:
        token, pos = _token(data, skip(data, pos), scan)
        context = _context(stack, ref)
        if token in (b"<<", b"["):
            if len(stack) >= _MAX_DEPTH:
                raise invalid_pdf("Превышена глубина структуры PDF")
            frame = ArrayState(data, pos) if token == b"[" else _Dictionary()
            stack.append((frame, context))
            continue
        if token in (b">>", b"]"):
            token = _close(stack, token, pos, scan)
        elif isinstance(token, tuple):
            scan.reference(context, token)
        if not stack:
            return token, pos
        stack[-1][0].add(token)
