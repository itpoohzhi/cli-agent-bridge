"""Strict Zero-I/O recovery of tool-call punctuation artifacts and missing EOF tags."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Final

from core.tool_tail_contract import parse_object_with_allowed_tail
from core.tool_trailing_quote_repair import (
    has_single_trailing_quote_suffix,
)

_WS: Final[str] = " \t\r\n"

__all__ = [
    "has_single_trailing_quote_suffix",
    "has_single_trailing_semicolon_suffix",
    "has_single_trailing_suffix",
    "strip_single_trailing_semicolon",
    "strip_single_trailing_suffix",
]


def has_single_trailing_semicolon_suffix(prefix: str) -> bool:
    """Проверяет, что строка оканчивается на `}` и ровно одну точку с запятой `;`."""
    trimmed = prefix.rstrip(_WS)
    return (
        len(trimmed) >= 2
        and trimmed[-1] == ";"
        and trimmed[:-1].rstrip(_WS).endswith("}")
    )


def strip_single_trailing_semicolon(text: str) -> str | None:
    """Срезает одиночную хвостовую `;` после валидного строгого JSON-объекта."""
    if not has_single_trailing_semicolon_suffix(text):
        return None
    res = parse_object_with_allowed_tail(text, max_extra_braces=0, strict=True)
    if res.ok and res.tail_kind == "trailing_semicolon":
        return text.rstrip(_WS)[:-1]
    return None


def has_single_trailing_suffix(prefix: str) -> bool:
    """Recognize a single punctuation artifact after the root closing brace."""
    trimmed = prefix.rstrip(_WS)
    return has_single_trailing_quote_suffix(prefix) or (
        bool(trimmed)
        and trimmed[-1] in ";,/"
        and trimmed[:-1].rstrip(_WS).endswith("}")
    )


def strip_single_trailing_suffix(text: str) -> str | None:
    """Remove only an allowed artifact after a strictly valid JSON object."""
    if not has_single_trailing_suffix(text):
        return None
    body = text.lstrip(_WS)
    res = parse_object_with_allowed_tail(body, max_extra_braces=0, strict=True)
    return body[: res.end_pos] if res.ok else None


def strict_tool_artifact_text(text: str, *, enabled: bool) -> str:
    """Validate artifacts before tolerant repairs can mask another corruption."""
    if not text.lstrip(_WS).startswith("{"):
        return text
    if not has_single_trailing_suffix(text):
        return text
    candidate = strip_single_trailing_suffix(text) if enabled else None
    if candidate is None:
        raise ValueError("invalid trailing tool artifact")
    return candidate


def recover_eof_tool_inner(
    raw: str,
    open_tag: str,
    close_tag: str,
    *,
    enabled: bool,
    parse_fn: Callable[[str], object | None],
    tool_names: Collection[str] | None = None,
) -> str | None:
    """Recover exactly one strict tool object at EOF, without repairing its body."""
    if not enabled or not raw.startswith(open_tag) or close_tag in raw:
        return None
    inner = raw[len(open_tag) :]
    if open_tag in inner:
        return None
    body = inner.lstrip(_WS)
    res = parse_object_with_allowed_tail(body, max_extra_braces=0, strict=True)
    if (
        not res.ok
        or res.obj is None
        or res.tail_kind
        not in {
            "clean",
            "trailing_quote",
            "trailing_semicolon",
            "trailing_comma",
            "trailing_comma_quote",
            "trailing_slash",
        }
    ):
        return None
    name = res.obj.get("name")
    if (
        not isinstance(name, str)
        or not name.strip()
        or not isinstance(res.obj.get("arguments"), dict)
    ):
        return None
    if tool_names is not None and name.strip() not in tool_names:
        return None
    candidate = body[: res.end_pos]
    return candidate if parse_fn(candidate) is not None else None
