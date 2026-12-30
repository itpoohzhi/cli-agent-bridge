"""Fail-closed recovery of complete JSON tool calls at EOF."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Final, Never, cast

FLAG_KEY: Final[str] = "BRIDGE_TOOL_EOF_MULTI_RECOVERY_ENABLED"
_WHITESPACE: Final[str] = " \t\r\n"
_TRUE_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_ALLOWED_ENVELOPE_KEYS: Final[frozenset[str]] = frozenset({"name", "arguments", "id"})


def is_eof_multi_recovery_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Read the opt-in flag without falling back from an explicitly empty env."""
    source = os.environ if env is None else env
    return source.get(FLAG_KEY, "").strip().lower() in _TRUE_VALUES


def _reject_dup(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_const(token: str) -> Never:
    raise ValueError(f"invalid JSON constant: {token}")


def _reject_non_finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON float: {raw}")
    return value


_DECODER: Final[json.JSONDecoder] = json.JSONDecoder(
    strict=True,
    object_pairs_hook=_reject_dup,
    parse_constant=_reject_const,
    parse_float=_reject_non_finite_float,
)


def _skip_space(raw: str, pos: int) -> int:
    while pos < len(raw) and raw[pos] in _WHITESPACE:
        pos += 1
    return pos


def _has_path_chars(value: str) -> bool:
    return "/" in value or "\\" in value or ".." in value or value == "."


def _valid_name(value: object, tool_names: AbstractSet[str] | None) -> bool:
    if not isinstance(value, str):
        return False
    if not value or value != value.strip() or _has_path_chars(value):
        return False
    return tool_names is None or value in tool_names


def _valid_id(call: dict[str, object]) -> bool:
    if "id" not in call:
        return True
    call_id = call["id"]
    if not isinstance(call_id, str):
        return False
    return bool(call_id) and call_id == call_id.strip() and not _has_path_chars(call_id)


def _valid_call(value: object, tool_names: AbstractSet[str] | None) -> bool:
    if not isinstance(value, dict):
        return False
    call = cast(dict[str, object], value)
    if not set(call.keys()).issubset(_ALLOWED_ENVELOPE_KEYS):
        return False
    if not _valid_name(call.get("name"), tool_names):
        return False
    if not _valid_id(call):
        return False
    return isinstance(call.get("arguments"), dict)


def _can_attempt_recovery(
    raw: str, open_tag: str, close_tag: str, *, enabled: bool, max_blocks: int
) -> int | None:
    if not enabled or max_blocks < 1 or not open_tag or close_tag in raw:
        return None
    start = _skip_space(raw, 0)
    return start if raw.startswith(open_tag, start) else None


def _decode_next_block(
    raw: str, pos: int, tool_names: AbstractSet[str] | None
) -> tuple[str, int] | None:
    if pos >= len(raw) or raw[pos] != "{":
        return None
    try:
        value, end_pos = _DECODER.raw_decode(raw, pos)
    except (ValueError, RecursionError):
        return None
    if not _valid_call(value, tool_names):
        return None
    return raw[pos:end_pos], _skip_space(raw, end_pos)


def recover_eof_multi_tool_blocks(
    raw: str,
    open_tag: str = "<tool_call>",
    close_tag: str = "</tool_call>",
    *,
    enabled: bool = False,
    tool_names: AbstractSet[str] | None = None,
    max_blocks: int = 32,
) -> tuple[str, ...] | None:
    """Return exact JSON slices only if the entire input is recoverable.

    Intentionally conservative: any ``close_tag`` fails closed, even inside a JSON string.
    """
    start = _can_attempt_recovery(
        raw, open_tag, close_tag, enabled=enabled, max_blocks=max_blocks
    )
    if start is None:
        return None
    blocks: list[str] = []
    pos = start
    while pos < len(raw):
        if len(blocks) >= max_blocks:
            return None
        if raw.startswith(open_tag, pos):
            pos = _skip_space(raw, pos + len(open_tag))
        decoded = _decode_next_block(raw, pos, tool_names)
        if decoded is None:
            return None
        block, pos = decoded
        blocks.append(block)
    return tuple(blocks) if blocks and pos == len(raw) else None
