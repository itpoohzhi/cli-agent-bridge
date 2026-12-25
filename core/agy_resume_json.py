from __future__ import annotations

# Pure Zero-I/O граница безопасной JSON-сериализации и дайджестов для agy resume.
from collections.abc import Sequence
import json
from typing import cast

from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH
from core.session_continuity import canonical_digest

__all__ = ("RESUME_JSON_MAX_DEPTH", "exceeds_json_text_depth", "exceeds_object_depth",
           "safe_canonical_digest", "safe_dumps_json", "safe_loads_dict")


def _step_string_state(ch: str, escaped: bool) -> tuple[bool, bool]:
    """Обновляет состояние сканера внутри JSON-строки."""
    if escaped:
        return True, False
    if ch == "\\":
        return True, True
    return (ch != '"', False)


def exceeds_json_text_depth(raw: str, max_depth: int = RESUME_JSON_MAX_DEPTH) -> bool:
    """Проверяет глубину скобок JSON-текста до вызова json.loads."""
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            in_string, escaped = _step_string_state(ch, escaped)
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            depth = max(0, depth - 1)
    return False


def _child_containers(node: object) -> list[object]:
    """Возвращает дочерние контейнеры dict/list/tuple."""
    if isinstance(node, dict):
        mapping = cast("dict[object, object]", node)
        pairs = (part for entry in mapping.items() for part in entry)
        return [part for part in pairs if isinstance(part, (dict, list, tuple))]
    if isinstance(node, (list, tuple)):
        items = cast("Sequence[object]", node)
        return [item for item in items if isinstance(item, (dict, list, tuple))]
    return []


def _record_height(node: object, active: set[int], heights: dict[int, int]) -> None:
    heights[id(node)] = max((1 + heights[id(c)] for c in _child_containers(node)), default=1)
    active.remove(id(node))


def exceeds_object_depth(value: object, max_depth: int = RESUME_JSON_MAX_DEPTH) -> bool:
    """Итеративный 3-цветный DFS: циклы и глубина общих подграфов за O(V+E)."""
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    active: set[int] = set()
    heights: dict[int, int] = {}
    while stack:
        node, depth, exiting = stack.pop()
        if not isinstance(node, (dict, list, tuple)):
            continue
        nid = id(node)
        if exiting:
            _record_height(node, active, heights)
            continue
        if nid in active:
            return True
        cached = heights.get(nid)
        if cached is not None:
            if depth + cached > max_depth:
                return True
            continue
        if depth + 1 > max_depth:
            return True
        active.add(nid)
        stack.append((node, depth, True))
        stack.extend((child, depth + 1, False) for child in _child_containers(node))
    return False


def safe_loads_dict(raw: str, *, max_depth: int = RESUME_JSON_MAX_DEPTH) -> dict[str, object] | None:
    """Безопасно парсит JSON-объект в dict с проверкой глубины."""
    if exceeds_json_text_depth(raw, max_depth):
        return None
    try:
        parsed: object = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else None


def safe_dumps_json(payload: object, *, max_depth: int = RESUME_JSON_MAX_DEPTH,
                    default_str: bool = False) -> str | None:
    """Безопасно сериализует объект в канонический JSON с проверкой глубины."""
    if exceeds_object_depth(payload, max_depth):
        return None
    try:
        return json.dumps(payload, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), default=str if default_str else None)
    except (TypeError, ValueError, RecursionError):
        return None


def safe_canonical_digest(messages: Sequence[object], scope: str = "") -> str | None:
    """Вычисляет canonical_digest с защитой от глубины и ошибок сериализации."""
    if exceeds_object_depth(messages):
        return None
    try:
        return canonical_digest(cast("list[dict[str, object]]", messages), scope=scope)
    except (TypeError, ValueError, RecursionError):
        return None
