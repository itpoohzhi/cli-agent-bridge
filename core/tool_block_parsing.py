"""Разбор блоков `<tool_call>`, линейный курсор закрытия и диагностика."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from core.tool_block_telemetry import (
    DuplicateJsonKeyError, format_malformed_telemetry_suffix, loads_strict_no_dups,
    try_loads_no_dups as _try_loads,
)
from core.tool_call_envelope import EnvelopeKind, extract_tool_call_name_strict
from core.tool_json_repair import (
    repair_invalid_json_escapes, repair_json_quotes_strict, repair_missing_closing_brace,
    repair_trailing_tool_noise, resolve_odd_quote_tool_close,
)
from core.tool_json_repair_policy import ToolJsonRepairPolicy, read_tool_json_repair_policy
from core.tool_schema_rescue import rescue_unquoted_arg_kv
from core.tool_trailing_semicolon_repair import strict_tool_artifact_text
from core.tool_tail_contract import BRACKET_TAILS, DEFAULT_MAX_EXTRA_BRACES, has_inline_prose, parse_object_with_allowed_tail

_DEFAULT_CLOSE_TAG: Final[str] = "</tool_call>"
_DEFAULT_WINDOW_CHARS: Final[int] = 120
_DEFAULT_REDACT_MARGIN_CHARS: Final[int] = 2048
_STRING_STOP_RE: Final[re.Pattern[str]] = re.compile(r'["\\]')
_OUTSIDE_STOP_RE: Final[re.Pattern[str]] = re.compile(r'["<]')
_ODD_SPAN_CACHE: dict[tuple[str, str], re.Pattern[str]] = {}
_SEMICOLON_TAILS: Final[frozenset[str]] = frozenset((
    "trailing_semicolon", "trailing_gt+trailing_semicolon",
    "extra_braces+trailing_gt+trailing_semicolon"))


def _is_resilience_enabled() -> bool:
    """Возвращает False при `BRIDGE_TOOL_RESILIENCE_MODE=off` (kill-switch)."""
    return os.environ.get("BRIDGE_TOOL_RESILIENCE_MODE", "").strip().lower() != "off"


def repair_invalid_single_quote_escape(text: str) -> str:
    """Заменяет невалидное JSON-экранирование `\\'` на `'` только внутри JSON-строк."""
    if "\\'" not in text:
        return text
    out: list[str] = []
    in_string, i, n = False, 0, len(text)
    while i < n:
        ch = text[i]
        if in_string and ch == "\\" and i + 1 < n:
            out.append("'" if text[i + 1] == "'" else text[i : i + 2])
            i += 2
            continue
        out.append(ch)
        in_string = not in_string if ch == '"' else in_string
        i += 1
    return "".join(out)


def _is_trailing_comma(text: str, comma_pos: int) -> bool:
    j, n = comma_pos + 1, len(text)
    while j < n and text[j] in " \t\r\n":
        j += 1
    return j < n and text[j] in "}]"


def _strip_trailing_commas(text: str) -> str:
    """Удаляет висячие запятые перед `}` и `]` только вне строковых литералов."""
    if "," not in text:
        return text
    out: list[str] = []
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            out.append(ch)
            escaped, in_string = (
                (False, True) if escaped else ((True, True) if ch == "\\" else (False, ch != '"'))
            )
            continue
        if ch != "," or not _is_trailing_comma(text, i):
            in_string = ch == '"'
            out.append(ch)
    return "".join(out)

def _recover_tail(
    text: str, *, max_extra_braces: int = DEFAULT_MAX_EXTRA_BRACES,
    allow_quote: bool = True, allow_semicolon: bool = False, allow_bracket: bool = False,
) -> dict[str, object] | None:
    res = parse_object_with_allowed_tail(text, max_extra_braces=max_extra_braces, allow_bracket_tail=allow_bracket)
    kind = res.tail_kind
    if not res.ok or kind in {"trailing_comma", "trailing_slash", "trailing_comma_quote"} or kind == "clean" or (not allow_quote and "trailing_quote" in kind):
        return None
    if not _is_resilience_enabled():
        return res.obj if kind == "extra_braces" else None
    if kind in BRACKET_TAILS:
        verdict = extract_tool_call_name_strict(text.lstrip(" \t\r\n")[:res.end_pos])
        return res.obj if verdict.kind is EnvelopeKind.STANDARD else None
    if "trailing_semicolon" not in kind:
        return res.obj
    if not allow_semicolon or kind not in _SEMICOLON_TAILS:
        return None
    strict = parse_object_with_allowed_tail(text, max_extra_braces=max_extra_braces, strict=True)
    return strict.obj if strict.ok else None

def recover_trailing_braces(text: str, *, max_extra_braces: int = DEFAULT_MAX_EXTRA_BRACES) -> dict[str, object] | None:
    """Первый JSON-объект с допустимым хвостом по SSOT-контракту; иначе None."""
    return _recover_tail(text, max_extra_braces=max_extra_braces, allow_semicolon=True)


def _try_candidate(
    candidate: str, *, allow_quote: bool = False, allow_strict_tail: bool = False
) -> tuple[bool, object]:
    if (res := _try_loads(candidate))[0]:
        return res
    cleaned = _strip_trailing_commas(candidate)
    if cleaned != candidate:
        if (res := _try_loads(cleaned))[0]:
            return res
        if (rec := _recover_tail(cleaned, allow_quote=allow_quote)) is not None:
            return True, rec
    rec = _recover_tail(candidate, allow_quote=allow_quote, allow_semicolon=allow_strict_tail, allow_bracket=allow_strict_tail)
    return (True, rec) if rec is not None else (False, None)

def _try_fallbacks(
    text: str, escaped: str, *, json_repair_enabled: bool,
    allowed: frozenset[str] | None, required: frozenset[str] | None,
) -> tuple[bool, object]:
    if _is_resilience_enabled() and allowed:
        rescued = rescue_unquoted_arg_kv(escaped, allowed_arg_keys=allowed, required_arg_keys=required)
        if rescued.rescued and rescued.text is not None:
            if (res := _try_candidate(rescued.text, allow_quote=True))[0]:
                return res
    if json_repair_enabled:
        from core.tool_brace_boundary_repair import repair_arguments_boundary

        repaired = repair_trailing_tool_noise(text) or repair_missing_closing_brace(escaped)
        if repaired is not None:
            if has_inline_prose(text, repaired) or extract_tool_call_name_strict(repaired).kind is not EnvelopeKind.STANDARD:
                return False, None
            return _try_candidate(repaired)
        boundary = repair_arguments_boundary(escaped, allowed_arg_keys=allowed, required_arg_keys=required)
        if boundary is not None and extract_tool_call_name_strict(boundary).kind is EnvelopeKind.STANDARD:
            return _try_candidate(boundary)
        quoted = repair_json_quotes_strict(
            text, escaped, allowed_arg_keys=allowed, required_arg_keys=required,
            policy=read_tool_json_repair_policy(),
        )
        if quoted is not None:
            return _try_candidate(repair_invalid_json_escapes(quoted))
        if allowed:
            from core.tool_json_multi_quote_repair import repair_multi_field_unescaped_quotes

            multi = repair_multi_field_unescaped_quotes(
                escaped, allowed_arg_keys=allowed, required_arg_keys=required,
            )
            if multi is not None and extract_tool_call_name_strict(multi).kind is EnvelopeKind.STANDARD:
                return _try_candidate(multi)
    return False, None

def loads_tolerant_json(
    text: str, *, json_repair_enabled: bool = False,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
) -> object:
    """Толерантный JSON-конвейер: strict -> escape -> schema-rescue -> quote-repair."""
    try:
        return loads_strict_no_dups(text)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, RecursionError):
            raise ValueError("JSON is nested too deeply") from exc
        if isinstance(exc, DuplicateJsonKeyError):
            raise
        cleaned = strict_tool_artifact_text(text, enabled=json_repair_enabled)
        if cleaned != text:
            return loads_strict_no_dups(cleaned)
        escaped = (
            repair_invalid_json_escapes(text) if json_repair_enabled
            else repair_invalid_single_quote_escape(text)
        )
        if (res := _try_candidate(escaped, allow_strict_tail=json_repair_enabled and escaped == text))[0]:
            return res[1]
        if (res := _try_fallbacks(
            text, escaped, json_repair_enabled=json_repair_enabled,
            allowed=allowed_arg_keys, required=required_arg_keys,
        ))[0]:
            return res[1]
        raise


@dataclass(slots=True)
class ToolCloseCursor:
    """Инкрементальный однопроходный курсор поиска `</tool_call>` вне JSON-строк."""

    close_tag: str = _DEFAULT_CLOSE_TAG
    start: int = 0
    pos: int = 0
    in_string: bool = False
    escaped: bool = False
    found: int = -1

    def find_close(self, buf: str, start: int = 0) -> int:
        """Возвращает индекс закрывающего тега вне JSON-строки или -1 при ожидании данных."""
        return advance_tool_close_scan(self, buf, start=start)


def _scan_in_string(buf: str, pos: int, escaped: bool) -> tuple[int, bool, bool]:
    n = len(buf)
    if escaped and pos < n:
        pos, escaped = pos + 1, False
    while pos < n:
        match = _STRING_STOP_RE.search(buf, pos)
        if match is None:
            return n, True, False
        j = match.start()
        if buf[j] == '"':
            return j + 1, False, False
        if j + 1 >= n:
            return n, True, True
        pos = j + 2
    return n, True, escaped


def _outside_stop_pattern(close_tag: str) -> re.Pattern[str]:
    if not close_tag or close_tag.startswith("<"):
        return _OUTSIDE_STOP_RE
    return re.compile('["' + re.escape(close_tag[0]) + "]")


def _scan_outside_string(buf: str, pos: int, close_tag: str) -> tuple[int, bool, int]:
    n, tag_len, pattern = len(buf), len(close_tag), _outside_stop_pattern(close_tag)
    while pos < n:
        match = pattern.search(buf, pos)
        if match is None:
            return n, False, -1
        j = match.start()
        if buf[j] == '"':
            return j + 1, True, -1
        if tag_len and buf.startswith(close_tag, j):
            return j, False, j
        if n - j < tag_len and close_tag.startswith(buf[j:]):
            return j, False, -1
        pos = j + 1
    return n, False, -1


def advance_tool_close_scan(cursor: ToolCloseCursor, buf: str, start: int = 0) -> int:
    """Инкрементально продвигает курсор `cursor` по `buf` за амортизированное время O(N)."""
    c = cursor
    if start != c.start or len(buf) < c.pos or c.pos < start:
        c.start = c.pos = start
        c.in_string = c.escaped = False
        c.found = -1
    if c.found != -1 and buf.startswith(c.close_tag, c.found):
        return c.found
    c.found, n = -1, len(buf)
    while c.pos < n:
        if c.in_string:
            c.pos, c.in_string, c.escaped = _scan_in_string(buf, c.pos, c.escaped)
            continue
        c.pos, c.in_string, found = _scan_outside_string(buf, c.pos, c.close_tag)
        if found != -1:
            c.found = found
            return found
        if not c.in_string:
            return -1
    return -1


def find_tool_close_outside_string(
    text: str, start: int = 0, close_tag: str = _DEFAULT_CLOSE_TAG
) -> int:
    """Позиция `</tool_call>` вне строковых литералов JSON в `text[start:]`, или -1."""
    cursor = ToolCloseCursor(close_tag=close_tag, start=start, pos=start)
    return advance_tool_close_scan(cursor, text, start=start)


def format_malformed_tool_block_log(
    raw_block: str, *, err_pos: int | None = None, window_chars: int = _DEFAULT_WINDOW_CHARS,
    redact_margin_chars: int = _DEFAULT_REDACT_MARGIN_CHARS,
    redact_fn: Callable[[str], str] | None = None,
) -> str:
    """Редактирует O(1)-окрестность `err_pos` без инъекции sentinel и режет окно."""
    pos = max(0, min(len(raw_block), 0 if err_pos is None else err_pos))
    win, span = max(0, window_chars), max(0, window_chars) + max(0, redact_margin_chars)
    pre_start = max(0, pos - span)
    pre_window = raw_block[pre_start : min(len(raw_block), pos + span)]
    redacted = redact_fn(pre_window) if redact_fn is not None else pre_window
    rel = pos - pre_start
    center = (rel if redact_fn is None or len(redacted) == len(pre_window)
        else min(len(redacted), len(redact_fn(pre_window[:rel])))
    )
    window = redacted[max(0, center - win) : center + win]
    suffix = format_malformed_telemetry_suffix(raw_block, err_pos=err_pos, diagnostics=redact_fn is not None)
    return f"malformed tool_call block raw={window} {suffix}"


def odd_span_regex(open_tag: str, close_tag: str) -> re.Pattern[str]:
    """Возвращает кэшированный regex для склеенных блоков `<tool_call>`."""
    key = (open_tag, close_tag)
    if key not in _ODD_SPAN_CACHE:
        pat = r'\}(?:(?:\s*,)?\s*")?(?:\s*(?:```|~~~))?\s*' + re.escape(close_tag) + r"\s*" + re.escape(open_tag)
        _ODD_SPAN_CACHE[key] = re.compile(pat)
    return _ODD_SPAN_CACHE[key]


def split_merged_odd_block(
    inner: str, open_tag: str, close_tag: str, parse_fn: Callable[[str], object | None], *, policy: ToolJsonRepairPolicy | None = None,
) -> tuple[str, str] | None:
    """Делит склеенный блок с нечётной кавычкой на первый валидный блок и хвост."""
    if close_tag not in inner or not odd_span_regex(open_tag, close_tag).search(inner):
        return None
    idx = resolve_odd_quote_tool_close(inner + close_tag, 0, close_tag, parse_fn, policy=read_tool_json_repair_policy() if policy is None else policy)
    return None if idx < 0 else (inner[:idx], inner[idx + len(close_tag) :] + close_tag)
