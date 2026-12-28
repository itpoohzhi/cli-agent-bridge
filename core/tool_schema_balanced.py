"""Безопасное сокращение описаний без изменения контрактов инструментов."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from typing import Final, Literal, cast

__all__ = [
    "CompactMode",
    "DEFAULT_TOOL_DESC_MAX_CHARS",
    "DEFAULT_PARAM_DESC_MAX_CHARS",
    "compact_tool_schemas",
    "verify_structural_equivalence",
]

CompactMode = Literal["off", "balanced"]
DEFAULT_TOOL_DESC_MAX_CHARS: Final[int] = 220
DEFAULT_PARAM_DESC_MAX_CHARS: Final[int] = 80

_Role = Literal["wrapper", "tool", "schema", "property", "properties", "schemas", "data"]
_SCHEMA_KEYS: Final[frozenset[str]] = frozenset({
    "items", "prefixItems", "additionalItems", "additionalProperties",
    "anyOf", "oneOf", "allOf", "not", "if", "then", "else", "contains",
    "propertyNames", "unevaluatedItems", "unevaluatedProperties",
})


def _root_role(value: object) -> _Role:
    if isinstance(value, dict):
        mapping = cast(dict[str, object], value)
        if isinstance(mapping.get("function"), dict):
            return "wrapper"
    return "tool"


def _child_role(role: _Role, key: str) -> _Role:
    # Имена свойств и содержимое литералов не являются ключами схемы.
    if role == "wrapper" and key == "function":
        return "tool"
    if role == "tool" and key == "parameters":
        return "schema"
    if role == "properties":
        return "property"
    if role == "schemas":
        return "schema"
    if role in ("schema", "property"):
        if key in ("properties", "patternProperties"):
            return "properties"
        if key in ("$defs", "definitions", "dependentSchemas"):
            return "schemas"
        if key in _SCHEMA_KEYS:
            return "schema"
    return "data"


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    # Максимальный префикс сохраняет первое предложение, если оно помещается.
    boundary = normalized.rfind(" ", 0, limit + 1)
    return normalized[:boundary] if boundary > 0 else normalized[:limit]


def _copy_node(
    value: object, role: _Role, tool_limit: int, param_limit: int,
) -> tuple[object, bool]:
    changed = False
    if role == "schema" and isinstance(value, list):
        items: list[object] = []
        for item in cast(list[object], value):
            copied, shrank = _copy_node(item, "schema", tool_limit, param_limit)
            items.append(copied)
            changed |= shrank
        return items, changed
    if role == "data" or not isinstance(value, dict):
        return deepcopy(value), False

    result: dict[str, object] = {}
    for key, child in cast(dict[str, object], value).items():
        if key == "description" and role in ("tool", "property") and isinstance(child, str):
            limit = tool_limit if role == "tool" else param_limit
            shortened = _shorten(child, limit)
            result[key] = shortened
            changed |= len(shortened) < len(child)
        else:
            copied, shrank = _copy_node(child, _child_role(role, key), tool_limit, param_limit)
            result[key] = copied
            changed |= shrank
    return result, changed


def compact_tool_schemas(
    tools: Sequence[object],
    *,
    mode: str = "off",
    tool_desc_max: int = DEFAULT_TOOL_DESC_MAX_CHARS,
    param_desc_max: int = DEFAULT_PARAM_DESC_MAX_CHARS,
) -> tuple[list[object], bool]:
    """Сокращает только длинные описания в явно разрешённом режиме."""
    if mode != "balanced":
        return list(tools), False

    tool_limit = max(40, tool_desc_max)
    param_limit = max(20, param_desc_max)
    result: list[object] = []
    changed = False
    for tool in tools:
        if not isinstance(tool, dict):
            result.append(tool)
            continue
        copied, shrank = _copy_node(tool, _root_role(tool), tool_limit, param_limit)
        result.append(copied)
        changed |= shrank
    return result, changed


def _equivalent(left: object, right: object, role: _Role) -> bool:
    # Строго различаем логические значения, целые и дробные числа.
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        original = cast(dict[str, object], left)
        compacted = cast(dict[str, object], right)
        if original.keys() != compacted.keys():
            return False
        for key, value in original.items():
            other = compacted[key]
            if (
                key == "description"
                and role in ("tool", "schema", "property")
                and isinstance(value, str)
                and isinstance(other, str)
            ):
                continue
            if not _equivalent(value, other, _child_role(role, key)):
                return False
        return True
    if isinstance(left, list):
        first = cast(list[object], left)
        second = cast(list[object], right)
        if len(first) != len(second):
            return False
        return all(_equivalent(a, b, role) for a, b in zip(first, second, strict=True))
    return left == right


def verify_structural_equivalence(
    original: Sequence[object], compacted: Sequence[object],
) -> bool:
    """Проверяет все структурные данные, исключая только текст описаний."""
    if len(original) != len(compacted):
        return False
    return all(
        _equivalent(before, after, _root_role(before))
        for before, after in zip(original, compacted, strict=True)
    )
