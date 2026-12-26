from __future__ import annotations

# Pure Zero-I/O 3-color DFS: depth, cycles, and expanded vs unique JSON char upper bound.
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH

RESUME_JSON_MAX_SHARED_CHARS = DEFAULT_RAW_MAX_CHARS
__all__ = ("RESUME_JSON_MAX_DEPTH", "RESUME_JSON_MAX_SHARED_CHARS", "exceeds_object_depth")

@dataclass(slots=True)
class _GraphState:
    max_depth: int
    max_expanded_chars: int | None
    max_shared_chars: int = RESUME_JSON_MAX_SHARED_CHARS
    default_str: bool = False
    active: set[int] = field(default_factory=set)
    heights: dict[int, int] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)
    atom_lens: dict[int, int] = field(default_factory=dict)
    unique_chars: int = 0

def _child_containers(node: object) -> list[object]:
    if isinstance(node, dict):
        return [v for v in cast("dict[object, object]", node).values() if isinstance(v, (dict, list, tuple))]
    return [v for v in cast("Sequence[object]", node) if isinstance(v, (dict, list, tuple))] if isinstance(node, (list, tuple)) else []

def _str_json_len(text: str) -> int:
    # Conservative ensure_ascii=False bound: control chars <= \uXXXX (6x), '"'/'\\' (2x).
    return len(text) + 2 + sum(5 if ord(c) < 32 else (1 if c in '"\\' else 0) for c in text)

def _primitive_len(value: object, default_str: bool) -> int:
    if value is None or isinstance(value, bool):
        return 5 if value is False else 4
    if isinstance(value, int):
        return (abs(value).bit_length() * 302) // 1000 + 3
    if isinstance(value, float):
        return 24
    if isinstance(value, str):
        return _str_json_len(value)
    return _str_json_len(str(value)) if default_str else 2

def _atom_len(value: object, state: _GraphState) -> int:
    aid = id(value)
    if (cached := state.atom_lens.get(aid)) is not None:
        return cached
    size = _primitive_len(value, state.default_str)
    state.atom_lens[aid] = size
    state.unique_chars += size
    return size

def _exceeds_budget(total: int, state: _GraphState) -> bool:
    return (state.max_expanded_chars is not None and total > state.max_expanded_chars) or (total - state.unique_chars > state.max_shared_chars)

def _value_len(val: object, state: _GraphState) -> int:
    return state.sizes[id(val)] if isinstance(val, (dict, list, tuple)) else _atom_len(val, state)

def _measure_dict(mapping: dict[object, object], state: _GraphState) -> int | None:
    state.unique_chars, total = state.unique_chars + 2, 2
    for idx, (key, val) in enumerate(mapping.items()):
        sep = 2 if idx else 1
        state.unique_chars += sep
        total += sep + _atom_len(key, state) + (0 if isinstance(key, str) else 2) + _value_len(val, state)
        if _exceeds_budget(total, state):
            return None
    return total

def _measure_seq(items: Sequence[object], state: _GraphState) -> int | None:
    state.unique_chars, total = state.unique_chars + 2, 2
    for idx, val in enumerate(items):
        sep = 1 if idx else 0
        state.unique_chars += sep
        total += sep + _value_len(val, state)
        if _exceeds_budget(total, state):
            return None
    return total

def _record_node(node: object, state: _GraphState) -> bool:
    nid = id(node)
    children = _child_containers(node)
    state.heights[nid] = max((1 + state.heights[id(c)] for c in children), default=1)
    total = _measure_dict(cast("dict[object, object]", node), state) if isinstance(node, dict) else _measure_seq(cast("Sequence[object]", node), state)
    state.active.remove(nid)
    if total is None or _exceeds_budget(total, state):
        return True
    state.sizes[nid] = total
    return False

def _visit_enter(node: object, depth: int, state: _GraphState, stack: list[tuple[object, int, bool]]) -> bool:
    nid = id(node)
    if nid in state.active:
        return True
    if (cached := state.heights.get(nid)) is not None:
        return depth + cached > state.max_depth or _exceeds_budget(state.sizes[nid], state)
    if depth + 1 > state.max_depth:
        return True
    state.active.add(nid)
    stack.append((node, depth, True))
    stack.extend((child, depth + 1, False) for child in _child_containers(node))
    return False

def exceeds_object_depth(value: object, max_depth: int = RESUME_JSON_MAX_DEPTH, *, max_expanded_chars: int | None = None, default_str: bool = False) -> bool:
    """3-цветный DFS: циклы, глубина и развёрнутый JSON-размер (общий бюджет или дублирование DAG)."""
    if max_expanded_chars is not None and max_expanded_chars < 1:
        return True
    state = _GraphState(max_depth=max_depth, max_expanded_chars=max_expanded_chars, default_str=default_str)
    if not isinstance(value, (dict, list, tuple)):
        return _exceeds_budget(_atom_len(value, state), state)
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        if (exiting and _record_node(node, state)) or (not exiting and _visit_enter(node, depth, state, stack)):
            return True
    return False
