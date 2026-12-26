from __future__ import annotations

# Pure Zero-I/O 3-color DFS on exact built-in types (identity checks only, no user hooks).
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast

from core.agy_resume_json_atoms import (
    RESUME_JSON_MAX_SHARED_CHARS,
    AtomBudgetState,
    charge_atom,
    charge_container_repeat,
    exceeds_absolute_budget,
    exceeds_final_budget,
)
from core.agy_resume_json_snapshot import is_empty_tuple, is_exact_atom, is_exact_container
from core.canonical_hash import _MAX_DEPTH as RESUME_JSON_MAX_DEPTH

__all__ = ("RESUME_JSON_MAX_DEPTH", "RESUME_JSON_MAX_SHARED_CHARS", "exceeds_object_depth")


@dataclass(slots=True)
class _GraphState:
    max_depth: int
    budget: AtomBudgetState
    active: set[int] = field(default_factory=set)
    heights: dict[int, int] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)
def _child_containers(node: object) -> list[object]:
    raw = dict.values(cast("dict[object, object]", node)) if type(node) is dict else cast("Sequence[object]", node)
    return [v for v in raw if is_exact_container(v)]
def _val_cost(val: object, budget: AtomBudgetState, sizes: dict[int, int]) -> int | None:
    if is_exact_container(val):
        return sizes[id(val)]
    return charge_atom(val, budget) if is_exact_atom(val) else None
def _measure_dict(mapping: dict[object, object], state: _GraphState) -> int | None:
    state.budget.unique_chars += 2
    total = 2
    for idx, (key, val) in enumerate(dict.items(mapping)):
        if not is_exact_atom(key):
            return None
        sep = 2 if idx else 1
        state.budget.unique_chars += sep
        klen = charge_atom(key, state.budget, is_key=True)
        if (vlen := _val_cost(val, state.budget, state.sizes)) is None:
            return None
        total += sep + klen + vlen
        if exceeds_absolute_budget(total, state.budget):
            return None
    return total


def _measure_seq(items: Sequence[object], state: _GraphState) -> int | None:
    state.budget.unique_chars += 2
    total = 2
    for idx, val in enumerate(items):
        sep = 1 if idx else 0
        state.budget.unique_chars += sep
        if (vlen := _val_cost(val, state.budget, state.sizes)) is None:
            return None
        total += sep + vlen
        if exceeds_absolute_budget(total, state.budget):
            return None
    return total


def _record_node(node: object, state: _GraphState) -> bool:
    nid = id(node)
    children = _child_containers(node)
    state.heights[nid] = max((1 + state.heights[id(c)] for c in children), default=1)
    total = _measure_dict(cast("dict[object, object]", node), state) if type(node) is dict else _measure_seq(cast("Sequence[object]", node), state)
    state.active.remove(nid)
    if total is None or exceeds_absolute_budget(total, state.budget):
        return True
    state.sizes[nid] = total
    return False


def _visit_enter(node: object, depth: int, state: _GraphState, stack: list[tuple[object, int, bool]]) -> bool:
    nid = id(node)
    if nid in state.active:
        return True
    if (cached := state.heights.get(nid)) is not None:
        if is_empty_tuple(node):
            state.budget.unique_chars += 2
        else:
            charge_container_repeat(state.sizes[nid], state.budget)
        return depth + cached > state.max_depth or exceeds_absolute_budget(state.sizes[nid], state.budget)
    if depth + 1 > state.max_depth:
        return True
    state.active.add(nid)
    stack.append((node, depth, True))
    stack.extend((child, depth + 1, False) for child in reversed(_child_containers(node)))
    return False


def _root_invalid(value: object, budget: AtomBudgetState) -> bool:
    return (not is_exact_atom(value)) or exceeds_absolute_budget(charge_atom(value, budget), budget)
def _bad_limits(max_expanded_chars: int | None, max_shared_chars: int | None) -> bool:
    return (max_expanded_chars is not None and max_expanded_chars < 1) or (max_shared_chars is not None and max_shared_chars < 0)
def exceeds_object_depth(
    value: object,
    max_depth: int = RESUME_JSON_MAX_DEPTH,
    *,
    max_expanded_chars: int | None = None,
    max_shared_chars: int | None = None,
) -> bool:
    """3-цветный DFS (только точные встроенные типы): циклы, глубина и единый бюджет DAG."""
    if _bad_limits(max_expanded_chars, max_shared_chars):
        return True
    budget = AtomBudgetState(max_expanded_chars=max_expanded_chars, max_shared_chars=max_shared_chars)
    state = _GraphState(max_depth=max_depth, budget=budget)
    if not is_exact_container(value):
        return _root_invalid(value, budget)
    stack: list[tuple[object, int, bool]] = [(value, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        if (exiting and _record_node(node, state)) or (not exiting and _visit_enter(node, depth, state, stack)):
            return True
    return exceeds_final_budget(budget)
