"""Исполняемый SSOT конечной грамматики допустимого хвоста после JSON-объекта."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final, cast

DEFAULT_MAX_EXTRA_BRACES: Final[int] = 16
BRACKET_TAILS: Final = frozenset({"trailing_bracket", "trailing_bracket_brace"})
_WS: Final[str] = " \t\r\n"

__all__ = [
    "BRACKET_TAILS",
    "DEFAULT_MAX_EXTRA_BRACES",
    "TailParseResult",
    "has_allowed_trailing_suffix",
    "has_inline_prose",
    "is_allowed_tail_suffix",
    "parse_object_with_allowed_tail",
    "strip_allowed_trailing_noise",
]


class _DuplicateKeyError(ValueError):
    """Внутреннее исключение при обнаружении дублирующегося ключа JSON."""


class _InvalidConstantError(ValueError):
    """Внутреннее исключение при обнаружении нестандартной константы JSON."""


@dataclass(frozen=True, slots=True)
class TailParseResult:
    """Результат разбора JSON-объекта с валидацией допустимого хвоста."""

    ok: bool
    obj: dict[str, object] | None
    tail_kind: str
    end_pos: int
    reason: str


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Отклоняет JSON-объекты с повторяющимися ключами на любом уровне вложенности."""
    parsed: dict[str, object] = {}
    for key, value in pairs:
        if key in parsed:
            raise _DuplicateKeyError(f"duplicate key: {key}")
        parsed[key] = value
    return parsed


def _reject_nonstandard_constant(token: str) -> object:
    """Отклоняет нестандартные константы JSON (`NaN`, `Infinity`, `-Infinity`)."""
    raise _InvalidConstantError(f"non-standard JSON constant: {token}")


def _skip_ws(text: str, pos: int) -> int:
    """Пропускает пробельные символы JSON, начиная с индекса `pos`."""
    n = len(text)
    while pos < n and text[pos] in _WS:
        pos += 1
    return pos


def _consume_extra_braces(text: str, pos: int) -> tuple[int, int]:
    """Считывает серию лишних закрывающих скобок `}` с пробелами между ними."""
    braces = 0
    n = len(text)
    while pos < n:
        pos = _skip_ws(text, pos)
        if pos >= n or text[pos] != "}":
            break
        braces += 1
        pos += 1
    return pos, braces


def _classify_tail_kind(braces: int, has_gt: bool, end_mark: str) -> str:
    """Возвращает канонический идентификатор вида допустимого непустого хвоста."""
    parts: list[str] = []
    if braces > 0:
        parts.append("extra_braces")
    if has_gt:
        parts.append("trailing_gt")
    if end_mark == ";":
        parts.append("trailing_semicolon")
    elif end_mark == '"':
        parts.append("trailing_quote")
    return "+".join(parts) if parts else "clean"


def is_allowed_tail_suffix(
    tail: str,
    *,
    max_extra_braces: int = DEFAULT_MAX_EXTRA_BRACES,
    allow_bracket_tail: bool = False,
) -> tuple[bool, str]:
    """Классифицирует точный хвост без внешних пробельных символов JSON."""
    trimmed = tail.strip(_WS)
    if not trimmed:
        return True, "clean"
    if allow_bracket_tail and trimmed in {"]", "]}"}:
        return True, "trailing_bracket" if trimmed == "]" else "trailing_bracket_brace"
    if trimmed in {",", "/"}:
        return True, "trailing_comma" if trimmed == "," else "trailing_slash"
    if trimmed.startswith(",") and trimmed[1:].strip(_WS) == '"':
        return True, "trailing_comma_quote"
    pos, braces = _consume_extra_braces(trimmed, 0)
    n = len(trimmed)
    has_gt = pos < n and trimmed[pos] == ">"
    if has_gt:
        pos = _skip_ws(trimmed, pos + 1)
    end_mark = trimmed[pos] if pos < n and trimmed[pos] in ';"' else ""
    if end_mark:
        pos += 1
    if pos != n:
        return False, "disallowed_tail"
    if braces > max(0, max_extra_braces):
        return False, "too_many_braces"
    return True, _classify_tail_kind(braces, has_gt, end_mark)


def has_inline_prose(text: str, candidate: str) -> bool:
    """После удаления шума отличает фразу от одиночного слова и отдельного абзаца."""
    body = text.lstrip(_WS)
    if not body.startswith(candidate):
        return False
    tail = body[len(candidate):].rstrip(_WS)
    words = tail.lstrip(_WS)
    gap = tail[:len(tail) - len(words)]
    return bool(words) and not words.isalpha() and gap.count("\n") < 2


def _raw_decode_object(body: str, *, strict: bool) -> tuple[object | None, int, str]:
    """Выполняет `raw_decode` с защитой от дубликатов ключей и NaN/Infinity."""
    decoder = json.JSONDecoder(
        strict=strict,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_nonstandard_constant,
    )
    try:
        obj, end = cast("tuple[object, int]", decoder.raw_decode(body))
    except _DuplicateKeyError:
        return None, 0, "duplicate_key"
    except _InvalidConstantError:
        return None, 0, "nonstandard_constant"
    except RecursionError:
        return None, 0, "recursion_error"
    except ValueError:
        return None, 0, "json_decode_error"
    return obj, end, "ok"


def parse_object_with_allowed_tail(
    text: str,
    *,
    max_extra_braces: int = DEFAULT_MAX_EXTRA_BRACES,
    strict: bool = False,
    allow_bracket_tail: bool = False,
) -> TailParseResult:
    """Разбирает первый JSON-объект и валидирует хвост по конечной грамматике."""
    body = text.lstrip(_WS)
    if not body:
        return TailParseResult(False, None, "", 0, "empty_input")
    obj, end, err = _raw_decode_object(body, strict=strict)
    if err != "ok":
        return TailParseResult(False, None, "", 0, err)
    if not isinstance(obj, dict):
        return TailParseResult(False, None, "", end, "not_json_object")
    tail_ok, tail_kind = is_allowed_tail_suffix(
        body[end:],
        max_extra_braces=max_extra_braces,
        allow_bracket_tail=allow_bracket_tail,
    )
    if not tail_ok:
        return TailParseResult(False, None, tail_kind, end, tail_kind)
    return TailParseResult(True, cast("dict[str, object]", obj), tail_kind, end, "ok")


def strip_allowed_trailing_noise(
    text: str,
    *,
    max_extra_braces: int = DEFAULT_MAX_EXTRA_BRACES,
    allow_bracket_tail: bool = False,
) -> str | None:
    """Возвращает срез `body[:end]` при непустом допустимом хвосте, иначе None."""
    body = text.lstrip(_WS)
    result = parse_object_with_allowed_tail(
        body, max_extra_braces=max_extra_braces, allow_bracket_tail=allow_bracket_tail,
    )
    if not result.ok or result.tail_kind == "clean":
        return None
    return body[: result.end_pos]


def has_allowed_trailing_suffix(prefix: str, *, allow_bracket_tail: bool = False) -> bool:
    """Синтаксически проверяет хвост без разбора JSON, сканируя только окончание.

    После `}` допускаются необязательные `>` и завершающий знак `;`, `"`, `/` или `,`.
    Окончание `}` с последующей `]` допускается только при `allow_bracket_tail=True`.
    """
    rest = prefix.rstrip(_WS)
    if not rest:
        return False
    if allow_bracket_tail and rest.endswith("]"):
        return rest[:-1].rstrip(_WS).endswith("}")
    if rest[-1] in ';",/':
        quote = rest[-1] == '"'
        rest = rest[:-1].rstrip(_WS)
        if quote and rest.endswith(","):
            rest = rest[:-1].rstrip(_WS)
    if rest.endswith(">"):
        rest = rest[:-1].rstrip(_WS)
    return rest.endswith("}")
