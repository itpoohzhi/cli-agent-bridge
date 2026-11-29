from collections.abc import Mapping
from typing import Any
import math

WIRE_TURN_CONTEXT_KEYS: frozenset[str] = frozenset({'session_id'})
_MAX_DEPTH = 16
_REJECT: object = object()


def _key_allowed(key: object, allowed_keys, reserved_keys) -> bool:
    return (
        isinstance(key, str)
        and not key.startswith('_')
        and key in allowed_keys
        and key not in reserved_keys
    )


def _clean_dict(mapping: dict[Any, Any], seen: set[int], depth: int) -> object:
    cleaned_dict: dict[str, Any] = {}
    for key, value in mapping.items():
        if not isinstance(key, str):
            return _REJECT
        cleaned = _clean_value(value, seen, depth + 1)
        if cleaned is _REJECT:
            return _REJECT
        cleaned_dict[key] = cleaned
    return cleaned_dict


def _clean_seq(
    seq: list[Any] | tuple[Any, ...], seen: set[int], depth: int
) -> object:
    cleaned_list: list[Any] = []
    for value in seq:
        cleaned = _clean_value(value, seen, depth + 1)
        if cleaned is _REJECT:
            return _REJECT
        cleaned_list.append(cleaned)
    return cleaned_list


def _clean_value(value: Any, seen: set[int], depth: int) -> object:
    if depth > _MAX_DEPTH:
        return _REJECT
    if isinstance(value, (type(None), bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _REJECT
    if not isinstance(value, (list, tuple, dict)):
        return _REJECT
    value_id = id(value)
    if value_id in seen:
        return _REJECT
    seen.add(value_id)
    try:
        if isinstance(value, dict):
            return _clean_dict(value, seen, depth)
        return _clean_seq(value, seen, depth)
    finally:
        seen.remove(value_id)


def sanitize_turn_context(
    turn_context,
    *,
    allowed_keys=WIRE_TURN_CONTEXT_KEYS,
    reserved_keys=(),
) -> dict[str, Any]:
    if not isinstance(turn_context, Mapping):
        return {}
    cleaned_context: dict[str, Any] = {}
    for key, value in turn_context.items():
        if not _key_allowed(key, allowed_keys, reserved_keys):
            continue
        cleaned = _clean_value(value, set(), 0)
        if cleaned is not _REJECT:
            cleaned_context[key] = cleaned
    return cleaned_context
