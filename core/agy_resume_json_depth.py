from __future__ import annotations

# Pure Zero-I/O 3-color DFS on exact built-in types: depth, cycles, shared DAG char bound.
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS, DEFAULT_REDACT_MARGIN_CHARS
from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH

RESUME_JSON_MAX_SHARED_CHARS = DEFAULT_RAW_MAX_CHARS
_LARGE_ATOM_CHARS = DEFAULT_REDACT_MARGIN_CHARS  # CPython non-interned SSOT margin (512).
_INT_LOG10_2_NUM, _INT_LOG10_2_DEN, _INT_SIGN_ROUND_PAD = 302, 1000, 3  # ceil(log10(2)) < 0.302.
_FLOAT_MAX_REPR_LEN = 24  # IEEE-754 double round-trip repr max chars.
_CONTAINER_TYPES = frozenset((dict, list, tuple))
_KEY_TYPES = frozenset((str, int, float, bool, type(None)))
__all__ = ("RESUME_JSON_MAX_DEPTH", "RESUME_JSON_MAX_SHARED_CHARS", "exceeds_object_depth")

@dataclass(slots=True)
class _GraphState:
    max_depth: int
    max_expanded_chars: int | None
    max_shared_chars: int = RESUME_JSON_MAX_SHARED_CHARS
    active: set[int] = field(default_factory=set)
    heights: dict[int, int] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)
    seen_large_atoms: set[int] = field(default_factory=set)
    shared_chars: int = 0

def _str_json_len(text: str) -> int:
    if text.isprintable():
        return len(text) + 2 + text.count('"') + text.count("\\")
    return len(text) + 2 + sum(5 if ord(c) < 32 else (1 if c in '"\\' else 0) for c in text)

def _primitive_len(value: object) -> int:
    t = type(value)
    if t is type(None) or t is bool:
        return 5 if value is False else 4
    if t is int:
        return (abs(cast("int", value)).bit_length() * _INT_LOG10_2_NUM) // _INT_LOG10_2_DEN + _INT_SIGN_ROUND_PAD
    if t is float:
        return _FLOAT_MAX_REPR_LEN
    return _str_json_len(cast("str", value)) if t is str else 2

def _atom_cost(value: object, state: _GraphState) -> int:
    size = _primitive_len(value)
    if type(value) is str and len(cast("str", value)) >= _LARGE_ATOM_CHARS:
        aid = id(value)
        if aid in state.seen_large_atoms:
            state.shared_chars += size
        else:
            state.seen_large_atoms.add(aid)
    return size
def _exceeds_budget(total: int, state: _GraphState) -> bool:
    return (state.max_expanded_chars is not None and total > state.max_expanded_chars) or state.shared_chars > state.max_shared_chars
def _child_containers(node: object) -> list[object]:
    if type(node) is dict:
        return [v for v in dict.values(cast("dict[object, object]", node)) if type(v) in _CONTAINER_TYPES]
    return [v for v in cast("Sequence[object]", node) if type(v) in _CONTAINER_TYPES]
def _val_cost(val: object, state: _GraphState) -> int:
    return state.sizes[id(val)] if type(val) in _CONTAINER_TYPES else _atom_cost(val, state)
def _measure_dict(mapping: dict[object, object], state: _GraphState) -> int | None:
    total = 2
    for idx, (key, val) in enumerate(dict.items(mapping)):
        if type(key) not in _KEY_TYPES:
            return None
        klen = _atom_cost(key, state) + (0 if type(key) is str else 2)
        total += (2 if idx else 1) + klen + _val_cost(val, state)
        if _exceeds_budget(total, state):
            return None
    return total

def _measure_seq(items: Sequence[object], state: _GraphState) -> int | None:
    total = 2
    for idx, val in enumerate(items):
        total += (1 if idx else 0) + _val_cost(val, state)
        if _exceeds_budget(total, state):
            return None
    return total
def _record_node(node: object, state: _GraphState) -> bool:
    nid = id(node)
    children = _child_containers(node)
    state.heights[nid] = max((1 + state.heights[id(c)] for c in children), default=1)
    total = _measure_dict(cast("dict[object, object]", node), state) if type(node) is dict else _measure_seq(cast("Sequence[object]", node), state)
    state.active.remove(nid)
    if total is None or _exceeds_budget(total, state):
        return True
    state.sizes[nid] = total
    return False
def _visit_enter(node: object, depth: int, state: _GraphState, stack: list[tuple[object, int, bool]]) -> bool:
    if type(node) not in _CONTAINER_TYPES:
        return True
    nid = id(node)
    if nid in state.active:
        return True
    if (cached := state.heights.get(nid)) is not None:
        state.shared_chars += state.sizes[nid]
        return depth + cached > state.max_depth or _exceeds_budget(state.sizes[nid], state)
    if depth + 1 > state.max_depth:
        return True
    state.active.add(nid)
    stack.append((node, depth, True))
    stack.extend((child, depth + 1, False) for child in _child_containers(node))
    return False
def _root_atom_exceeds(value: object, state: _GraphState) -> bool:
    return (isinstance(value, (dict, list, tuple, str, int, float)) and type(value) not in _KEY_TYPES) or _exceeds_budget(_atom_cost(value, state), state)
def exceeds_object_depth(value: object, max_depth: int = RESUME_JSON_MAX_DEPTH, *, max_expanded_chars: int | None = None) -> bool:
    """3-цветный DFS (только точные встроенные типы): циклы, глубина и бюджет DAG."""
    if max_expanded_chars is not None and max_expanded_chars < 1:
        return True
    state = _GraphState(max_depth=max_depth, max_expanded_chars=max_expanded_chars)
    if type(value) not in _CONTAINER_TYPES:
        return _root_atom_exceeds(value, state)
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        if (exiting and _record_node(node, state)) or (not exiting and _visit_enter(node, depth, state, stack)):
            return True
    return False
