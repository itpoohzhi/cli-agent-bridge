from __future__ import annotations

# Pure Zero-I/O SSOT проверки точных встроенных типов и двухфазный снимок без TOCTOU.
from collections.abc import Sequence
from typing import cast

_Pending = list[tuple[object, object, object]]
_BUILTIN_BASES = (dict, list, tuple, str, int, float)
__all__ = ("is_builtin_subclass", "is_empty_tuple", "is_exact_atom", "is_exact_container", "snapshot_exact")


def is_exact_container(value: object) -> bool:
    """True только для точных dict, list, tuple (без подклассов и user hooks)."""
    t = type(value)
    return t is dict or t is list or t is tuple


def is_exact_atom(value: object) -> bool:
    """True только для None, bool, str, int, float (без подклассов и user hooks)."""
    t = type(value)
    return value is None or t is bool or t is str or t is int or t is float


def is_builtin_subclass(value: object) -> bool:
    """True для подклассов встроенных типов без вызова __class__, __hash__, __eq__."""
    return False if (is_exact_container(value) or is_exact_atom(value)) else issubclass(type(value), _BUILTIN_BASES)


def is_empty_tuple(node: object) -> bool:
    """True для пустого точного tuple () — синглтона CPython."""
    return type(node) is tuple and not cast("tuple[object, ...]", node)


def _validate_captured_values(values: list[object], depth: int, max_depth: int) -> list[object]:
    if any(is_builtin_subclass(v) for v in values):
        raise TypeError("builtin subclass forbidden")
    if any(is_empty_tuple(v) for v in values) and depth + 2 > max_depth:
        raise TypeError("depth limit on empty tuple")
    return [v for v in values if is_exact_container(v) and not is_empty_tuple(v)]


def _capture_entries(node: object, depth: int, max_depth: int) -> tuple[object, list[object]]:
    if type(node) is dict:
        pairs = list(dict.items(cast("dict[object, object]", node)))
        if any(not is_exact_atom(k) for k, _ in pairs):
            raise TypeError("unsupported dict key")
        return pairs, _validate_captured_values([v for _, v in pairs], depth, max_depth)
    seq = list(cast("Sequence[object]", node))
    return seq, _validate_captured_values(seq, depth, max_depth)


def _slot_value(val: object, memo: dict[int, object], pending: _Pending, slot: tuple[object, object]) -> object:
    if is_empty_tuple(val):
        return []
    if is_exact_container(val):
        return memo[id(val)]
    if is_exact_atom(val):
        return val
    pending.append((slot[0], slot[1], val))
    return None


def _populate_node(nid: int, captured: object, memo: dict[int, object], pending: _Pending) -> None:
    target = memo[nid]
    if type(target) is dict:
        for key, val in cast("list[tuple[object, object]]", captured):
            target[key] = _slot_value(val, memo, pending, (target, key))
    else:
        tlist = cast("list[object]", target)
        for idx, val in enumerate(cast("list[object]", captured)):
            tlist.append(_slot_value(val, memo, pending, (tlist, idx)))


def _resolve_pending(pending: _Pending, default_str: bool) -> None:
    if pending and not default_str:
        raise TypeError("unsupported value")
    str_cache: dict[int, str] = {}
    for target, key, val in pending:
        vid = id(val)
        if (text := str_cache.get(vid)) is None:
            try:
                text = str(val)
            except Exception as exc:
                raise TypeError("default_str conversion failed") from exc
            if type(text) is not str:
                raise TypeError("non-exact str from __str__")
            str_cache[vid] = text
        if type(target) is dict:
            cast("dict[object, object]", target)[key] = text
        else:
            cast("list[object]", target)[cast("int", key)] = text


def _compute_height(node: object, raw: object, heights: dict[int, int]) -> int:
    vals = [v for _, v in cast("list[tuple[object, object]]", raw)] if type(node) is dict else cast("list[object]", raw)
    return max((1 + (1 if is_empty_tuple(c) else heights[id(c)]) for c in vals if is_exact_container(c)), default=1)
def _bad_reentry(nid: int, depth: int, max_depth: int, active: set[int], heights: dict[int, int]) -> bool:
    return nid in active or depth + 1 > max_depth or (nid in heights and depth + heights[nid] > max_depth)
def _walk_snapshot(root: object, max_depth: int) -> tuple[object, _Pending]:
    memo, captured, heights = cast("dict[int, object]", {}), cast("dict[int, object]", {}), cast("dict[int, int]", {})
    active, keepalive, pending = cast("set[int]", set()), cast("list[object]", []), cast("_Pending", [])
    stack: list[tuple[object, int, bool]] = [(root, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        nid = id(node)
        if exiting:
            raw = captured.pop(nid)
            _populate_node(nid, raw, memo, pending)
            heights[nid] = _compute_height(node, raw, heights)
            active.remove(nid)
        elif _bad_reentry(nid, depth, max_depth, active, heights):
            raise TypeError("cycle or depth limit")
        elif nid not in memo:
            entries, children = _capture_entries(node, depth, max_depth)
            keepalive.append(node)
            memo[nid], captured[nid] = ({} if type(node) is dict else []), entries
            active.add(nid)
            stack.append((node, depth, True))
            stack.extend((c, depth + 1, False) for c in children)
    return memo[id(root)], pending


def snapshot_exact(root: object, max_depth: int, default_str: bool) -> object:
    """Фаза 1: снимок точных контейнеров и глубин без user hooks. Фаза 2: одиночный str(val)."""
    if is_exact_atom(root):
        return root
    if is_builtin_subclass(root):
        raise TypeError("builtin subclass forbidden")
    if not is_exact_container(root):
        box: _Pending = [([None], 0, root)]
        _resolve_pending(box, default_str)
        return cast("list[object]", box[0][0])[0]
    snap, pending = _walk_snapshot(root, max_depth)
    _resolve_pending(pending, default_str)
    return snap
