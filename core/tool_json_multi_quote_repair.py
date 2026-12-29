"""Консервативное восстановление строковых аргументов по схеме."""

import json
import re
from collections.abc import Set as AbstractSet
from typing import Final, NoReturn

from core.tool_call_envelope import EnvelopeKind, _path_like, extract_tool_call_name_strict
from core.tool_json_quote_scan import is_escaped_quote, reject_dup

MAX_MULTI_QUOTE_FIELDS: Final[int] = 4
_STRUCTURAL_TAGS: Final[tuple[str, ...]] = ("</tool>", "<tool_call>", "</tool_call>")
_WS = re.compile(r"[ \t\r\n]*")
_STRING = r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
_TOKEN = re.compile("|".join((_STRING, *map(re.escape, _STRUCTURAL_TAGS))))
_ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _reject_constant(_value: str) -> NoReturn:
    raise ValueError("Недопустимая числовая константа")


_STRICT = json.JSONDecoder(strict=True, object_pairs_hook=reject_dup, parse_constant=_reject_constant)
_LOOSE = json.JSONDecoder(strict=False, object_pairs_hook=reject_dup, parse_constant=_reject_constant)


def _has_structural_tag(body: str) -> bool:
    return any(match[0] in _STRUCTURAL_TAGS for match in _TOKEN.finditer(body))


def _ws(body: str, pos: int) -> int:
    match = _WS.match(body, pos)
    return pos if match is None else match.end()


def _member(body: str, pos: int) -> tuple[str, int]:
    key: object
    key, end = _STRICT.raw_decode(body, _ws(body, pos))
    colon = _ws(body, end)
    if not isinstance(key, str) or body[colon : colon + 1] != ":":
        raise ValueError
    return key, _ws(body, colon + 1)


def _is_valid_args_close_tail(body: str, pos: int, seen_top_keys: AbstractSet[str]) -> bool:
    pending = {"name", "id"} - seen_top_keys
    pos = _ws(body, pos)
    try:
        while body[pos : pos + 1] == ",":
            key, pos = _member(body, pos + 1)
            if key not in pending:
                return False
            pending.remove(key)
            value: object
            value, pos = _STRICT.raw_decode(body, pos)
            if not isinstance(value, str) or not value or (key == "name" and _path_like(value)):
                return False
            pos = _ws(body, pos)
    except ValueError:
        return False
    return "name" not in pending and body[pos:] == "}"


def _boundary(
    body: str, pos: int, remaining: AbstractSet[str], top: AbstractSet[str],
) -> tuple[str | None, int] | None:
    pos = _ws(body, pos)
    if body[pos : pos + 1] == "}" and _is_valid_args_close_tail(body, pos + 1, top):
        return None, pos
    if body[pos : pos + 1] == ",":
        try:
            key, _ = _member(body, pos + 1)
        except ValueError:
            return None
        if key in remaining:
            return key, pos
    return None


def _find_unique_string_end(
    body: str, start: int, remaining: AbstractSet[str], top: AbstractSet[str],
) -> int:
    markers: set[str | None] = set()
    first = -1
    q = body.find('"', start)
    while q >= 0:
        if not is_escaped_quote(body, q, start):
            candidate = _boundary(body, q + 1, remaining, top)
            if candidate is not None:
                marker, _ = candidate
                if marker in markers:
                    raise ValueError
                markers.add(marker)
                if first < 0:
                    first = q
        q = body.find('"', q + 1)
    if first < 0:
        raise ValueError
    return first


def _escape_string_body(raw: str) -> tuple[str, bool]:
    parts: list[str] = []
    pos = 0
    changed_ctrl = False
    while pos < len(raw):
        ch = raw[pos]
        if ch == "\\":
            match = _ESCAPE.match(raw, pos)
            if match is not None:
                parts.append(match[0])
                pos = match.end()
                continue
        if ord(ch) < 32:
            changed_ctrl = True
            parts.append({"\n": r"\n", "\r": r"\r", "\t": r"\t"}.get(ch, f"\\u{ord(ch):04x}"))
        else:
            parts.append("\\" + ch if ch in '\\"' else ch)
        pos += 1
    return "".join(parts), changed_ctrl


def _repair_arguments_object(
    body: str, start_pos: int, allowed: AbstractSet[str], seen_top_keys: AbstractSet[str],
) -> tuple[str, int, set[str], bool]:
    if body[start_pos : start_pos + 1] != "{":
        raise ValueError
    parts: list[str] = []
    seen: set[str] = set()
    remaining = set(allowed)
    repaired_fields = ctrl_fixed = 0
    pos = _ws(body, start_pos + 1)
    if body[pos : pos + 1] == "}":
        return "{}", pos + 1, seen, False
    while True:
        key, pos = _member(body, pos)
        remaining.remove(key) if key in remaining else None
        if key not in allowed or key in seen:
            raise ValueError
        seen.add(key)
        if body[pos : pos + 1] == '"':
            end = -1
            try:
                _, end = _LOOSE.raw_decode(body, pos)
            except ValueError:
                pass
            if end < 0 or _boundary(body, end, remaining, seen_top_keys) is None:
                end = _find_unique_string_end(body, pos + 1, remaining, seen_top_keys) + 1
                repaired_fields += 1
                if repaired_fields > MAX_MULTI_QUOTE_FIELDS:
                    raise ValueError
            raw, fixed = _escape_string_body(body[pos + 1 : end - 1])
            ctrl_fixed += int(fixed)
            encoded = f'"{raw}"'
        else:
            value: object
            value, end = _LOOSE.raw_decode(body, pos)
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        parts.append(f"{json.dumps(key, ensure_ascii=False)}:{encoded}")
        pos = _ws(body, end)
        if body[pos : pos + 1] == "}":
            return "{" + ",".join(parts) + "}", pos + 1, seen, bool(repaired_fields or ctrl_fixed)
        if body[pos : pos + 1] != ",":
            raise ValueError
        pos += 1


def repair_multi_field_unescaped_quotes(
    text: str, *, allowed_arg_keys: AbstractSet[str] | None = None,
    required_arg_keys: AbstractSet[str] | None = None,
) -> str | None:
    """Исправляет кавычки и управляющие символы только в известном конверте."""
    body = text.strip(" \t\r\n")
    if not allowed_arg_keys or not (body.startswith("{") and body.endswith("}")):
        return None
    try:
        _ = _STRICT.decode(body)
    except (ValueError, RecursionError):
        pass
    else:
        return None
    top: set[str] = set()
    parts: list[str] = []
    seen: set[str] = set()
    changed = False
    pos = 1
    try:
        while True:
            key, start = _member(body, pos)
            if key in top or key not in {"name", "id", "arguments"}:
                return None
            top.add(key)
            if key == "arguments":
                encoded, pos, seen, changed = _repair_arguments_object(body, start, allowed_arg_keys, top)
            else:
                value: object
                value, pos = _STRICT.raw_decode(body, start)
                if not isinstance(value, str) or not value or (key == "name" and _path_like(value)):
                    return None
                encoded = body[start:pos]
            parts.append(f'"{key}":{encoded}')
            pos = _ws(body, pos)
            if body[pos:] == "}":
                break
            if body[pos : pos + 1] != ",":
                return None
            pos += 1
    except (ValueError, RecursionError):
        return None
    if not changed or not {"name", "arguments"} <= top or "id" in top & allowed_arg_keys:
        return None
    if required_arg_keys and not frozenset(required_arg_keys) <= seen:
        return None
    repaired = "{" + ",".join(parts) + "}"
    if _has_structural_tag(repaired) or extract_tool_call_name_strict(repaired).kind is not EnvelopeKind.STANDARD:
        return None
    return repaired
