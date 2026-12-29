"""Fail-closed repairs at the boundary of a tool call's arguments object."""

from __future__ import annotations

import re
from collections.abc import Iterator

from core.tool_call_envelope import _path_like
from core.tool_tail_contract import parse_object_with_allowed_tail

MAX_BOUNDARY_CANDIDATES = 8
_PREFIX = re.compile(r'^\{\s*"arguments"\s*:\s*\{')
_STRUCTURAL_TAGS = ("</tool>", "<tool_call>", "</tool_call>")


def _has_structural_tag(body: str) -> bool:
    in_string = escaped = False
    for idx, ch in enumerate(body):
        if escaped:
            escaped = False
        elif in_string and ch == '\\':
            escaped = True
        elif ch == '"':
            in_string = not in_string
        elif not in_string and ch == '<' and body.startswith(_STRUCTURAL_TAGS, idx):
            return True
    return False
_META = re.compile(r'\s*"(?:id|name)"\s*:')
_ARG = re.compile(r'\s*,\s*"(?!(?:id|name)")([^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"\s*:')


def _scan(body: str) -> tuple[int, bool, list[int], int | None]:
    depth = 0
    in_string = escaped = False
    commas: list[int] = []
    close: int | None = None
    for pos, char in enumerate(body):
        if in_string:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 1 and close is None:
                close = pos
        elif char == ',' and depth == 2 and _META.match(body, pos + 1):
            commas.append(pos)
    return depth, in_string, commas, close


def _candidates(
    body: str, depth: int, commas: list[int], close: int | None
) -> Iterator[str]:
    if depth == 1:
        for pos in commas:
            yield body[:pos] + '}' + body[pos:]
    elif close is not None:
        after = close + 1
        if depth == -1 and _ARG.match(body, after):
            yield body[:close] + body[after:]
        elif depth == 0 and _META.match(body, after):
            yield body[:after] + ',' + body[after:]


def _valid(
    candidate: str,
    allowed: frozenset[str] | None,
    required: frozenset[str] | None,
) -> bool:
    parsed = parse_object_with_allowed_tail(candidate, strict=True)
    if not parsed.ok or parsed.obj is None:
        return False
    payload, tail_kind = parsed.obj, parsed.tail_kind
    if tail_kind != 'clean' or payload.keys() not in (
        {'arguments', 'name'}, {'arguments', 'id', 'name'}
    ):
        return False
    name: object = payload['name']
    call_id: object = payload.get('id')
    args: object = payload['arguments']
    if not isinstance(name, str) or not name or name != name.strip() or _path_like(name):
        return False
    if 'id' in payload and (not isinstance(call_id, str) or not call_id):
        return False
    if allowed is not None and 'id' in payload and 'id' in allowed:
        return False
    if not isinstance(args, dict):
        return False
    if ('name' in args and args['name'] != name) or ('id' in args and args['id'] != call_id):
        return False
    keys = frozenset(key for key in args if isinstance(key, str))
    return (
        len(keys) == len(args)
        and (allowed is None or keys <= allowed)
        and (required is None or required <= keys)
    )


def _repair(
    body: str,
    allowed: frozenset[str] | None,
    required: frozenset[str] | None,
    *,
    expected_depth: int | None = None,
) -> str | None:
    if not _PREFIX.match(body) or not body.endswith('}'):
        return None
    if _has_structural_tag(body):
        return None
    depth, in_string, commas, close = _scan(body)
    if in_string or (expected_depth is not None and depth != expected_depth):
        return None
    if depth == 1 and len(commas) > MAX_BOUNDARY_CANDIDATES:
        return None
    valid: str | None = None
    for candidate in _candidates(body, depth, commas, close):
        if _valid(candidate, allowed, required):
            if valid is not None:
                return None
            valid = candidate
    return valid


def repair_missing_arguments_close(
    body: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
) -> str | None:
    return _repair(body, allowed_arg_keys, required_arg_keys, expected_depth=1)


def repair_early_arguments_close(
    body: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
) -> str | None:
    return _repair(body, allowed_arg_keys, required_arg_keys, expected_depth=-1)


def repair_missing_comma_before_meta(
    body: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
) -> str | None:
    return _repair(body, allowed_arg_keys, required_arg_keys, expected_depth=0)


def is_early_arguments_close_shape(text: str) -> bool:
    """True только для структурной формы ранней `}` внутри объекта `arguments`."""
    body = text.strip(' \t\r\n')
    if not _PREFIX.match(body) or not body.endswith('}') or _has_structural_tag(body):
        return False
    depth, in_string, _commas, close = _scan(body)
    return not in_string and depth == -1 and close is not None and bool(_ARG.match(body, close + 1))


def repair_arguments_boundary(
    text: str,
    *,
    allowed_arg_keys: frozenset[str] | None = None,
    required_arg_keys: frozenset[str] | None = None,
) -> str | None:
    return _repair(text.strip(' \t\r\n'), allowed_arg_keys, required_arg_keys)
