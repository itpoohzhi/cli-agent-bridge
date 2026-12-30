"""Fail-closed recovery of complete JSON tool calls at EOF."""

import json
import math
import os
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Final, Never, cast

FLAG_KEY: Final[str] = "BRIDGE_TOOL_EOF_MULTI_RECOVERY_ENABLED"
_WHITESPACE: Final[str] = " \t\r\n"
_TRUE_VALUES: Final = frozenset({"1", "true", "yes", "on"})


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


_DECODER: Final = json.JSONDecoder(
    strict=True,
    object_pairs_hook=_reject_dup,
    parse_constant=_reject_const,
    parse_float=_reject_non_finite_float,
)


def _skip_space(raw: str, pos: int) -> int:
    while pos < len(raw) and raw[pos] in _WHITESPACE:
        pos += 1
    return pos


def _valid_call(value: object, tool_names: AbstractSet[str] | None) -> bool:
    if not isinstance(value, dict):
        return False
    call = cast(dict[str, object], value)
    name = call.get("name")
    if not isinstance(name, str) or not name.strip():
        return False
    if not isinstance(call.get("arguments"), dict):
        return False
    return tool_names is None or name.strip() in tool_names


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
    if not enabled or max_blocks < 1 or not open_tag:
        return None
    start = _skip_space(raw, 0)
    if not raw.startswith(open_tag, start) or close_tag in raw:
        return None
    blocks: list[str] = []
    pos = start
    while pos < len(raw):
        if len(blocks) >= max_blocks:
            return None
        if raw.startswith(open_tag, pos):
            pos = _skip_space(raw, pos + len(open_tag))
        elif not blocks:
            return None
        if pos >= len(raw) or raw[pos] != "{":
            return None
        try:
            value, end_pos = _DECODER.raw_decode(raw, pos)
        except (ValueError, RecursionError):
            return None
        if not _valid_call(value, tool_names):
            return None
        blocks.append(raw[pos:end_pos])
        pos = _skip_space(raw, end_pos)
    return tuple(blocks) if blocks else None
