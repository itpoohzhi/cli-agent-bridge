from __future__ import annotations

# Pure Zero-I/O iterative 3-color DFS for depth, cycles, and expanded DAG size.
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH

RESUME_JSON_MAX_EXPANDED_NODES = DEFAULT_RAW_MAX_CHARS

__all__ = (
    "RESUME_JSON_MAX_DEPTH",
    "RESUME_JSON_MAX_EXPANDED_NODES",
    "exceeds_object_depth",
)


@dataclass(slots=True)
class _GraphState:
    max_depth: int
    max_nodes: int
    active: set[int] = field(default_factory=set)
    heights: dict[int, int] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)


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


def _record_node(node: object, state: _GraphState) -> bool:
    """Фиксирует высоту и развёрнутый размер; True при превышении бюджета."""
    nid = id(node)
    children = _child_containers(node)
    state.heights[nid] = max((1 + state.heights[id(c)] for c in children), default=1)
    total = 1
    for child in children:
        total += state.sizes[id(child)]
        if total > state.max_nodes:
            state.active.remove(nid)
            return True
    state.sizes[nid] = total
    state.active.remove(nid)
    return False


def _visit_enter(
    node: object,
    depth: int,
    state: _GraphState,
    stack: list[tuple[object, int, bool]],
) -> bool:
    """Обрабатывает вход в контейнер; True при нарушении цикла/глубины/размера."""
    nid = id(node)
    if nid in state.active:
        return True
    cached = state.heights.get(nid)
    if cached is not None:
        return depth + cached > state.max_depth or state.sizes[nid] > state.max_nodes
    if depth + 1 > state.max_depth:
        return True
    state.active.add(nid)
    stack.append((node, depth, True))
    stack.extend((child, depth + 1, False) for child in _child_containers(node))
    return False


def exceeds_object_depth(
    value: object,
    max_depth: int = RESUME_JSON_MAX_DEPTH,
    *,
    max_expanded_nodes: int = RESUME_JSON_MAX_EXPANDED_NODES,
) -> bool:
    """Итеративный 3-цветный DFS: циклы, глубина и развёрнутый размер за O(V+E)."""
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    state = _GraphState(max_depth=max_depth, max_nodes=max_expanded_nodes)
    while stack:
        node, depth, exiting = stack.pop()
        if not isinstance(node, (dict, list, tuple)):
            continue
        if exiting:
            if _record_node(node, state):
                return True
        elif _visit_enter(node, depth, state, stack):
            return True
    return False
