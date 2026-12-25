"""Чистый Zero-I/O ремонт JSON-escape, неэкранированных `"` и EOF-поиск нечётных `"`."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Final, cast, final

from core.tool_json_quote_scan import repair_unescaped_json_quotes_core
from core.tool_json_repair_policy import (
    DEFAULT_TOOL_JSON_REPAIR_POLICY,
    ToolJsonRepairPolicy,
    read_tool_json_repair_policy,
)
from core.tool_tail_contract import parse_object_with_allowed_tail
from core.tool_trailing_semicolon_repair import (
    has_single_trailing_quote_suffix,
    has_single_trailing_suffix,
    strip_single_trailing_suffix,
)

DEFAULT_MAX_QUOTE_CANDIDATES: Final[int] = DEFAULT_TOOL_JSON_REPAIR_POLICY.max_quote_candidates
DEFAULT_MAX_VERIFY_CHARS: Final[int] = DEFAULT_TOOL_JSON_REPAIR_POLICY.max_verify_chars
DEFAULT_MAX_NESTING_DEPTH: Final[int] = DEFAULT_TOOL_JSON_REPAIR_POLICY.max_nesting_depth
DEFAULT_MAX_ODD_CLOSE_CANDIDATES: Final[int] = (
    DEFAULT_TOOL_JSON_REPAIR_POLICY.max_odd_close_candidates
)
_JSON_MARKERS: Final[re.Pattern[str]] = re.compile(r'["\\<]')
_STR_LIT_RE: Final[re.Pattern[str]] = re.compile(r'"(?:[^"\\]|\\.)*"?')
_IN_STR_ESC_RE: Final[re.Pattern[str]] = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt]|.)')
_JSON_LITERALS: Final[frozenset[str]] = frozenset(("true", "false", "null", "NaN", "Infinity"))
_CALL_KEYS: Final[frozenset[str]] = frozenset(("name", "arguments", "id", "type"))
_PROSE_FORBIDDEN: Final[tuple[str, ...]] = (
    *("```", "{", "}", "<tool_call", "</tool_call"),
    *("<function_call", "</function_call", "<invoke", "</invoke"),
)


def _fix_one_escape(match: re.Match[str]) -> str:
    seq = match.group(0)
    return "'" if seq == "\\'" else (seq if (len(seq) == 6 or seq[1] in '"\\/bfnrt') else "\\" + seq)


def repair_invalid_json_escapes(text: str) -> str:
    """String-aware O(N) ремонт невалидных JSON-escape: `\\'` -> `'`, прочие `\\<c>` -> `\\\\<c>`."""
    if "\\" not in text:
        return text
    return _STR_LIT_RE.sub(lambda m: _IN_STR_ESC_RE.sub(_fix_one_escape, m.group(0)), text)


def repair_unescaped_json_quotes(
    text: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
    max_candidates: int | None = None,
    policy: ToolJsonRepairPolicy | None = None,
) -> str | None:
    """Fail-closed O(N) ремонт неэкранированных `"` в одном строковом значении JSON."""
    effective_policy = DEFAULT_TOOL_JSON_REPAIR_POLICY if policy is None else policy
    return repair_unescaped_json_quotes_core(
        text,
        allowed_arg_keys=allowed_arg_keys,
        required_arg_keys=required_arg_keys,
        max_candidates=max_candidates,
        policy=effective_policy,
        escape_repair_fn=repair_invalid_json_escapes,
    )


def _strict_object(candidate: str) -> dict[str, object] | None:
    result = parse_object_with_allowed_tail(candidate, strict=True)
    return result.obj if result.ok and result.tail_kind == "clean" else None


def _is_named_call(obj: dict[str, object]) -> bool:
    name = obj.get("name")
    return isinstance(name, str) and bool(name) and isinstance(obj.get("arguments"), dict)


def _is_prose_paragraph(tail: str) -> bool:
    """Абзац прозы после пустой строки: с буквы, не с JSON-литерала, без тегов, `{}` и ```."""
    return (
        re.match(r"^\s*\n\s*\n\S", tail) is not None
        and not any(marker in tail for marker in _PROSE_FORBIDDEN)
        and re.match(r"[A-Za-zА-Яа-яЁё]", tail.lstrip()) is not None
        and tail.split()[0] not in _JSON_LITERALS
    )


def repair_missing_closing_brace(text: str) -> str | None:
    """Fail-closed добавляет ровно одну внешнюю `}` к объекту вызова инструмента."""
    body = text.strip(" \t\r\n")
    if not (body.startswith("{") and body.endswith("}")):
        return None
    depth, in_string, escaped = 0, False, False
    for char in body:
        if escaped:
            escaped = False
        elif in_string:
            escaped, in_string = char == "\\", char != '"'
        elif char == '"':
            in_string = True
        elif char in "{}":
            depth += 1 if char == "{" else -1
    if in_string or depth != 1:
        return None
    candidate = body + "}"
    obj = _strict_object(candidate)
    if obj is None or not _is_named_call(obj) or not set(obj) <= _CALL_KEYS:
        return None
    return candidate


def repair_trailing_tool_noise(text: str) -> str | None:
    """Удаляет буквенный мусор после arguments/объекта или абзац прозы после объекта."""
    body = text.strip(" \t\r\n")
    inside = False
    try:
        _, end = cast("tuple[object, int]", json.JSONDecoder().raw_decode(body))
        candidate, tail = body[:end], body[end:]
    except json.JSONDecodeError as exc:
        prefix = body[: exc.pos].rstrip(" \t\r\n")
        if not body.endswith("}") or not prefix.endswith("}"):
            return None
        candidate, tail, inside = prefix + "}", body[exc.pos : -1], True
    except (ValueError, RecursionError):
        return None
    words = tail.split()
    alpha_noise = (
        bool(words)
        and all(word.isalpha() and word not in _JSON_LITERALS for word in words)
        and all(ch.isalpha() or ch in " \t\r\n" for ch in tail)
    )
    prose = not alpha_noise and not inside and _is_prose_paragraph(tail)
    if not (alpha_noise or prose):
        return None
    obj = _strict_object(candidate)
    if obj is None or not isinstance(obj.get("arguments"), dict):
        return None
    if prose and not _is_named_call(obj):
        return None
    if inside and next(reversed(obj)) != "arguments":
        return None
    return candidate


def repair_json_quotes_strict(
    raw_text: str,
    escaped_text: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
    policy: ToolJsonRepairPolicy | None = None,
) -> str | None:
    """Строгий ремонт суффикса или неэкранированных кавычек в tool_call JSON."""
    if has_single_trailing_suffix(raw_text):
        return strip_single_trailing_suffix(raw_text)
    return repair_unescaped_json_quotes(
        escaped_text,
        allowed_arg_keys=allowed_arg_keys,
        required_arg_keys=required_arg_keys,
        policy=policy,
    )


def resolve_odd_quote_tool_close(
    buf: str,
    start: int,
    close_tag: str,
    parse_fn: Callable[[str], object | None],
    *,
    policy: ToolJsonRepairPolicy | None = None,
) -> int:
    """На EOF ищет строго единственное валидное закрытие `close_tag` после `}`."""
    if not close_tag:
        return -1
    max_odd = (DEFAULT_TOOL_JSON_REPAIR_POLICY if policy is None else policy).max_odd_close_candidates
    candidates: list[int] = []
    pos = buf.find(close_tag, start)
    while pos != -1:
        raw_prefix = buf[start:pos].rstrip(" \t\r\n")
        prefix = raw_prefix[:-3].rstrip(" \t\r\n") if raw_prefix.endswith(("```", "~~~")) else raw_prefix
        if prefix.endswith("}") or has_single_trailing_quote_suffix(raw_prefix):
            candidates.append(pos)
            if len(candidates) > max_odd:
                return -1
        pos = buf.find(close_tag, pos + 1)
    valid = [end for end in candidates if parse_fn(buf[start:end]) is not None]
    return valid[0] if len(valid) == 1 else -1


@final
class ActiveBlockScanner:
    """Инкрементальный O(N) сканер активного `<tool_call>` для ToolCallParser."""

    __slots__ = ("_close_tail", "_policy", "close_tag", "escaped", "in_string", "open_tag", "parts")

    _policy: ToolJsonRepairPolicy | None
    open_tag: str
    close_tag: str
    in_string: bool
    escaped: bool
    _close_tail: str
    parts: list[str]

    def __init__(
        self,
        open_tag: str = "<tool_call>",
        close_tag: str = "</tool_call>",
        *,
        policy: ToolJsonRepairPolicy | None = None,
    ) -> None:
        self._policy = policy
        self.parts = []
        self.reset(open_tag, close_tag)

    def reset(self, open_tag: str, close_tag: str) -> None:
        self.open_tag, self.close_tag = open_tag, close_tag
        self.in_string, self.escaped, self._close_tail = False, False, ""
        self.parts.clear()

    def unclosed_text(self) -> str:
        return "".join(self.parts) + self._close_tail

    def _step_char(self, text: str, index: int) -> tuple[int, tuple[str | None, str] | None]:
        char = text[index]
        if char == "\\" and self.in_string:
            self.escaped = index + 2 > len(text)
            return index + 2, None
        if char == '"':
            self.in_string = not self.in_string
            return index + 1, None
        if char == "<" and not self.in_string:
            tail = text[index:]
            if len(tail) < len(self.close_tag) and self.close_tag.startswith(tail):
                self.parts.append(text[:index])
                self._close_tail = tail
                return index, (None, "")
            if tail.startswith(self.close_tag):
                self.parts.append(text[:index])
                inner = "".join(self.parts)
                self.parts.clear()
                return index, (inner, text[index + len(self.close_tag) :])
        return index + 1, None

    def feed(self, text: str) -> tuple[str | None, str]:
        text, self._close_tail = (self._close_tail + text, "") if self._close_tail else (text, "")
        index = 1 if (self.escaped and text) else 0
        self.escaped = False if index else self.escaped
        while (match := _JSON_MARKERS.search(text, index)) is not None:
            index, result = self._step_char(text, match.start())
            if result is not None:
                return result
        self.parts.append(text)
        return None, ""

    def recover_odd_close(
        self,
        parse_fn: Callable[[str], object | None],
        *,
        policy: ToolJsonRepairPolicy | None = None,
    ) -> tuple[str, str] | None:
        raw = self.unclosed_text()
        effective = (
            policy
            if policy is not None
            else (self._policy if self._policy is not None else read_tool_json_repair_policy())
        )
        end = resolve_odd_quote_tool_close(
            raw, 0, self.close_tag, parse_fn, policy=effective
        )
        return None if end == -1 else (raw[:end], raw[end + len(self.close_tag) :])
