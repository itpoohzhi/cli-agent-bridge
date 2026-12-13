"""Строгий Zero-I/O ремонт одиночной лишней точки с запятой после JSON-объекта."""

from __future__ import annotations

from typing import Final

from core.tool_tail_contract import parse_object_with_allowed_tail
from core.tool_trailing_quote_repair import (
    has_single_trailing_quote_suffix,
    strip_single_trailing_quote,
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
    """Проверяет наличие одиночного хвостового артефакта (`"` или `;`) после `}`."""
    return has_single_trailing_quote_suffix(prefix) or (
        has_single_trailing_semicolon_suffix(prefix)
    )


def strip_single_trailing_suffix(text: str) -> str | None:
    """Удаляет одиночную хвостовую кавычку или точку с запятой после JSON-объекта."""
    if has_single_trailing_quote_suffix(text):
        return strip_single_trailing_quote(text)
    if has_single_trailing_semicolon_suffix(text):
        return strip_single_trailing_semicolon(text)
    return None
