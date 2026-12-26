from __future__ import annotations

# Pure Zero-I/O граница безопасной JSON-сериализации и дайджестов для agy resume.
from collections.abc import Sequence
import json
from typing import cast

from core.agy_resume_json_depth import (
    RESUME_JSON_MAX_DEPTH,
    RESUME_JSON_MAX_SHARED_CHARS,
    exceeds_object_depth,
)
from core.session_continuity import canonical_digest

_KEY_TYPES = frozenset((str, int, float, bool, type(None)))
_BUILTIN_BASES = (dict, list, tuple, str, int, float)
__all__ = (
    "RESUME_JSON_MAX_DEPTH", "RESUME_JSON_MAX_SHARED_CHARS",
    "exceeds_json_text_depth", "exceeds_object_depth",
    "safe_canonical_digest", "safe_dumps_json", "safe_loads_dict",
)

def exceeds_json_text_depth(raw: str, max_depth: int = RESUME_JSON_MAX_DEPTH) -> bool:
    """Проверяет глубину скобок JSON-текста до вызова json.loads."""
    depth, in_string, escaped = 0, False, False
    for ch in raw:
        if in_string:
            in_string, escaped = (True, False) if escaped else ((True, True) if ch == "\\" else (ch != '"', False))
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            depth = max(0, depth - 1)
    return False

def safe_loads_dict(raw: str, *, max_depth: int = RESUME_JSON_MAX_DEPTH) -> dict[str, object] | None:
    """Безопасно парсит JSON-объект в dict с проверкой глубины."""
    if exceeds_json_text_depth(raw, max_depth):
        return None
    try:
        parsed: object = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return cast("dict[str, object]", parsed) if type(parsed) is dict else None

def _snap_atom(val: object, str_cache: dict[int, str], default_str: bool) -> object:
    t = type(val)
    if t in _KEY_TYPES:
        return val
    if isinstance(val, _BUILTIN_BASES) or not default_str:
        raise TypeError("unsupported type for safe JSON snapshot")
    vid = id(val)
    if (cached := str_cache.get(vid)) is None:
        cached = str(val)
        str_cache[vid] = cached
    return cached

def _populate_snap(node: object, memo: dict[int, object], str_cache: dict[int, str], default_str: bool) -> None:
    nid = id(node)
    if type(node) is dict:
        target = cast("dict[object, object]", memo[nid])
        for key, val in dict.items(cast("dict[object, object]", node)):
            if type(key) not in _KEY_TYPES:
                raise TypeError("unsupported dict key")
            target[key] = memo[id(val)] if type(val) in (dict, list, tuple) else _snap_atom(val, str_cache, default_str)
    else:
        target_list = cast("list[object]", memo[nid])
        target_list.extend(memo[id(v)] if type(v) in (dict, list, tuple) else _snap_atom(v, str_cache, default_str) for v in cast("Sequence[object]", node))

def _exact_children(node: object) -> list[object]:
    raw = dict.values(cast("dict[object, object]", node)) if type(node) is dict else cast("Sequence[object]", node)
    return [c for c in raw if type(c) in (dict, list, tuple)]

def _snapshot_exact(root: object, max_depth: int, default_str: bool) -> object:
    if type(root) not in (dict, list, tuple):
        return _snap_atom(root, {}, default_str)
    memo, str_cache, active = cast("dict[int, object]", {}), cast("dict[int, str]", {}), cast("set[int]", set())
    stack: list[tuple[object, int, bool]] = [(root, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        nid = id(node)
        if exiting:
            _populate_snap(node, memo, str_cache, default_str)
            active.remove(nid)
        elif type(node) not in (dict, list, tuple) or nid in active or depth + 1 > max_depth:
            raise TypeError("cycle, subclass, or depth limit")
        elif nid not in memo:
            memo[nid] = {} if type(node) is dict else []
            active.add(nid)
            stack.append((node, depth, True))
            stack.extend((c, depth + 1, False) for c in _exact_children(node))
    return memo[id(root)]

def safe_dumps_json(
    payload: object, *, max_depth: int = RESUME_JSON_MAX_DEPTH,
    max_expanded_chars: int | None = None, default_str: bool = False,
) -> str | None:
    """Снимок точных типов + проверка глубины/бюджета DAG + канонический JSON."""
    try:
        snap = _snapshot_exact(payload, max_depth, default_str)
        if exceeds_object_depth(snap, max_depth, max_expanded_chars=max_expanded_chars):
            return None
        return json.dumps(snap, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=None)
    except (TypeError, ValueError, RecursionError):
        return None

def safe_canonical_digest(messages: Sequence[object], scope: str = "") -> str | None:
    """Вычисляет canonical_digest с защитой от глубины, циклов и раздувания DAG."""
    try:
        if exceeds_object_depth(messages):
            return None
        return canonical_digest(cast("list[dict[str, object]]", messages), scope=scope)
    except (TypeError, ValueError, RecursionError):
        return None
