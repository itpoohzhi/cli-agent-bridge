"""Zero-I/O редактирование диагностического фрагмента вызова инструмента (CLM-10).

Белый список: дословно выходят лишь имена служебных тегов, пунктуация, структурные ключи и
безопасное имя инструмента; прочее — маска типа/длины, без расчёта на распознавание секрета.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Final, cast

from core.tool_block_telemetry import loads_strict_no_dups

_DEFAULT_MAX_CHARS: Final[int] = 256
_SHA8_LEN: Final[int] = 8
_MAX_NAME_DIGITS: Final[int] = 4
_OPEN_TAG: Final[str] = "<tool_call>"
_CLOSE_TAG: Final[str] = "</tool_call>"
# Ключи, которые можно показать даже в битом входе, где границы строк недостоверны.
_KNOWN_KEYS: Final[frozenset[str]] = frozenset(
    "name arguments parameters function tool tool_name action type id path file_path command content".split()
)
_NESTED_KEYS: Final[frozenset[str]] = frozenset(("arguments", "parameters", "function"))
_SAFE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z_-]{0,31}")
_SAFE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_CREDENTIAL_SHAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:sk|fk|rk|pk)-|gh[pousr]_|github_pat_|xox[abprs]-|akia|aiza|ya29\.|eyj", re.IGNORECASE
)
_SECRET_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"bearer|basic|authorization|cookie|token|secret|passw|api[_-]?key|sk-|gh[pousr]_|akia", re.IGNORECASE
)
# Имя доверяется только как первый ключ корневого объекта.
_LEADING_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r'\A\s*(?:<tool_call>\s*)?\{\s*"name"\s*:\s*(?P<value>"[^"\\]{1,64}")'
)
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<tag><(?P<slash>/?)(?P<tag_name>tool_call|tool|invoke|function|parameter)\b[^<>]*>)"
    r"""|(?P<string>"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?\Z)|'[^'\\]*(?:\\.[^'\\]*)*(?:'|\\?\Z))"""
    r"|(?P<punct>[{}\[\],:=])|(?P<space>\s+)"
    r"|(?P<literal>(?:true|false|null|-?\d+(?:\.\d+)?)(?![\w.+-]))"
    r"""|(?P<bare>[^{}\[\],:="'<]+|<)""",
    re.DOTALL,
)
_KEY_COLON_RE: Final[re.Pattern[str]] = re.compile(r"\s*:")


@dataclass(frozen=True, slots=True)
class RedactedFragment:
    """Безопасный для лога фрагмент и корреляционные признаки сырого входа."""

    fragment: str
    snippet_sha8: str
    original_len: int
    truncated: bool


def _safe_name(value: str) -> bool:
    return (
        _SAFE_NAME_RE.fullmatch(value) is not None
        and _CREDENTIAL_SHAPE_RE.search(value) is None
        and sum(char.isdigit() for char in value) <= _MAX_NAME_DIGITS
    )


def _placeholder(value: object) -> str:
    if isinstance(value, str):
        return f"<str:{len(value)}>"
    if isinstance(value, bool):
        return "<bool>"
    if value is None:
        return "<null>"
    if isinstance(value, (int, float)):
        return "<num>"
    return "<obj>" if isinstance(value, dict) else "<arr>"


def _render_key(key: str) -> str:
    safe_key = _SAFE_KEY_RE.fullmatch(key) is not None and _CREDENTIAL_SHAPE_RE.search(key) is None
    return f'"{key}"' if safe_key else f'"<key:{len(key)}>"'


def _render_value(key: str, value: object, *, envelope: bool, nest: bool) -> str:
    if nest and key in _NESTED_KEYS and isinstance(value, dict):
        is_fn = key == "function"
        return _render_object(cast("dict[str, object]", value), envelope=is_fn, nest=is_fn)
    if envelope and key == "name" and isinstance(value, str) and _safe_name(value):
        return f'"{value}"'
    return _placeholder(value)


def _render_object(obj: dict[str, object], *, envelope: bool, nest: bool) -> str:
    """Конверт и один уровень аргументов; более глубокие структуры — только тип."""
    parts = [f"{_render_key(key)}:{_render_value(key, value, envelope=envelope, nest=nest)}" for key, value in obj.items()]
    return "{" + ",".join(parts) + "}"


def _render_json(raw: str) -> str | None:
    """Структурный рендер валидного JSON-объекта (в т.ч. в `<tool_call>`), иначе None."""
    body = raw.strip()
    head = _OPEN_TAG if body.startswith(_OPEN_TAG) else ""
    tail = _CLOSE_TAG if body.endswith(_CLOSE_TAG) else ""
    try:
        parsed = loads_strict_no_dups(body.removeprefix(head).removesuffix(tail))
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    return head + _render_object(cast("dict[str, object]", parsed), envelope=True, nest=True) + tail


def _mask_literal(text: str) -> str:
    if text == "null":
        return "<null>"
    return "<bool>" if text in ("true", "false") else "<num>"


def _mask_string(match: re.Match[str], raw: str, name_start: int) -> str:
    text = match.group(0)
    closed = len(text) > 1 and text.endswith(text[0])
    content = text[1:-1] if closed else text[1:]
    if match.start() == name_start and _safe_name(content):
        return text
    if closed and content in _KNOWN_KEYS and _KEY_COLON_RE.match(raw, match.end()):
        return text
    return "<redacted-secret>" if _SECRET_HINT_RE.search(content) else f"<str:{len(content)}>"


def _mask_token(match: re.Match[str], raw: str, name_start: int) -> str:
    kind, text = match.lastgroup, match.group(0)
    if kind == "tag":
        return f"<{match['slash']}{match['tag_name']}>"
    if kind == "punct":
        return text
    if kind == "space":
        return " "
    if kind == "literal":
        return _mask_literal(text)
    if kind == "string":
        return _mask_string(match, raw, name_start)
    return "<redacted-secret>" if _SECRET_HINT_RE.search(text) else "<redacted>"


def _render_tokens(raw: str, limit: int) -> str:
    """Проход по не-JSON/усечённому входу с обрывом сразу после превышения `limit`."""
    leading = _LEADING_NAME_RE.match(raw)
    name_start = -1 if leading is None else leading.start("value")
    out = ""
    for match in _TOKEN_RE.finditer(raw):
        out += _mask_token(match, raw, name_start)
        if len(out) > limit:
            break
    return out


def redact_tool_fragment(raw: str, *, max_chars: int = _DEFAULT_MAX_CHARS) -> RedactedFragment:
    """Редактирует значения аргументов и режет результат строго до `max_chars`."""
    limit = max(0, max_chars)
    rendered = _render_json(raw)
    if rendered is None:
        rendered = _render_tokens(raw, limit)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:_SHA8_LEN]
    return RedactedFragment(rendered[:limit], digest, len(raw), len(rendered) > limit)
