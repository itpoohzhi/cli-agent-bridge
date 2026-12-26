from __future__ import annotations

# Pure Zero-I/O 3-color DFS on exact built-in types (identity checks only, no user hooks).
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from core.agy_capacity_guard import DEFAULT_RAW_MAX_CHARS
from core.agy_resume_json_snapshot import is_empty_tuple, is_exact_atom, is_exact_container
from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH

RESUME_JSON_MAX_SHARED_CHARS = DEFAULT_RAW_MAX_CHARS
_INT_LOG10_2_NUM, _INT_LOG10_2_DEN, _INT_SIGN_ROUND_PAD = 302, 1000, 3  # log10(2) < 302/1000; +3 sign/rounding.
_FLOAT_MAX_REPR_LEN = 24  # IEEE-754 double round-trip repr max chars.
_SMALL_INT_MIN, _SMALL_INT_MAX = -5, 256  # CPython documented small-int singleton cache.
__all__ = ("RESUME_JSON_MAX_DEPTH", "RESUME_JSON_MAX_SHARED_CHARS", "exceeds_object_depth")
@dataclass(slots=True)
class _GraphState:
    max_depth: int
    max_expanded_chars: int | None
    max_shared_chars: int = RESUME_JSON_MAX_SHARED_CHARS
    active: set[int] = field(default_factory=set)
    heights: dict[int, int] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)
    atom_shared: dict[int, int] = field(default_factory=dict)
    shared_chars: int = 0
def _str_json_len(text: str) -> int:
    if text.isprintable():
        return len(text) + 2 + text.count('"') + text.count("\\")
    return len(text) + 2 + sum(5 if ord(c) < 32 else (1 if c in '"\\' else 0) for c in text)
def _primitive_len(value: object) -> int:
    t = type(value)
    if value is None or t is bool:
        return 5 if value is False else 4
    if t is int:
        return (abs(cast("int", value)).bit_length() * _INT_LOG10_2_NUM) // _INT_LOG10_2_DEN + _INT_SIGN_ROUND_PAD
    return _FLOAT_MAX_REPR_LEN if t is float else _str_json_len(cast("str", value))
def _atom_cost(value: object, state: _GraphState) -> int | None:
    size = _primitive_len(value)
    t = type(value)
    if t is str or t is float or (t is int and (cast("int", value) < _SMALL_INT_MIN or cast("int", value) > _SMALL_INT_MAX)):
        aid = id(value)
        if aid in state.atom_shared:
            state.atom_shared[aid] += size
            if state.atom_shared[aid] > state.max_shared_chars:
                return None
        else:
            state.atom_shared[aid] = 0
    return size
def _exceeds_budget(total: int, state: _GraphState) -> bool:
    return (state.max_expanded_chars is not None and total > state.max_expanded_chars) or state.shared_chars > state.max_shared_chars
def _child_containers(node: object) -> list[object]:
    raw = dict.values(cast("dict[object, object]", node)) if type(node) is dict else cast("Sequence[object]", node)
    return [v for v in raw if is_exact_container(v)]
def _val_cost(val: object, state: _GraphState) -> int | None:
    return state.sizes[id(val)] if is_exact_container(val) else (_atom_cost(val, state) if is_exact_atom(val) else None)
def _measure_dict(mapping: dict[object, object], state: _GraphState) -> int | None:
    total = 2
    for idx, (key, val) in enumerate(dict.items(mapping)):
        if not is_exact_atom(key):
            return None
        klen, vlen = _atom_cost(key, state), _val_cost(val, state)
        if klen is None or vlen is None:
            return None
        total += (2 if idx else 1) + klen + (0 if type(key) is str else 2) + vlen
        if _exceeds_budget(total, state):
            return None
    return total
def _measure_seq(items: Sequence[object], state: _GraphState) -> int | None:
    total = 2
    for idx, val in enumerate(items):
        if (vlen := _val_cost(val, state)) is None:
            return None
        total += (1 if idx else 0) + vlen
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
    nid = id(node)
    if nid in state.active:
        return True
    if (cached := state.heights.get(nid)) is not None:
        if not is_empty_tuple(node):
            state.shared_chars += state.sizes[nid]
        return depth + cached > state.max_depth or _exceeds_budget(state.sizes[nid], state)
    if depth + 1 > state.max_depth:
        return True
    state.active.add(nid)
    stack.append((node, depth, True))
    stack.extend((child, depth + 1, False) for child in _child_containers(node))
    return False
def _root_atom_exceeds(value: object, state: _GraphState) -> bool:
    if not is_exact_atom(value):
        return True
    cost = _atom_cost(value, state)
    return cost is None or _exceeds_budget(cost, state)
def exceeds_object_depth(value: object, max_depth: int = RESUME_JSON_MAX_DEPTH, *, max_expanded_chars: int | None = None) -> bool:
    """3-цветный DFS (только точные встроенные типы): циклы, глубина и бюджет DAG."""
    if max_expanded_chars is not None and max_expanded_chars < 1:
        return True
    state = _GraphState(max_depth=max_depth, max_expanded_chars=max_expanded_chars)
    if not is_exact_container(value):
        return _root_atom_exceeds(value, state)
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        if (exiting and _record_node(node, state)) or (not exiting and _visit_enter(node, depth, state, stack)):
            return True
    return False
