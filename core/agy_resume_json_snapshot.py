from __future__ import annotations

# Pure Zero-I/O SSOT проверки точных встроенных типов и двухфазный снимок без TOCTOU.
from collections.abc import Sequence
from typing import cast

_Pending = list[tuple[object, object, object]]
__all__ = ("is_empty_tuple", "is_exact_atom", "is_exact_container", "snapshot_exact")


def is_exact_container(value: object) -> bool:
    """True только для точных dict, list, tuple (без подклассов и user hooks)."""
    t = type(value)
    return t is dict or t is list or t is tuple


def is_exact_atom(value: object) -> bool:
    """True только для None, bool, str, int, float (без подклассов и user hooks)."""
    t = type(value)
    return value is None or t is bool or t is str or t is int or t is float


def is_empty_tuple(node: object) -> bool:
    """True для пустого точного tuple () — синглтона CPython."""
    return type(node) is tuple and not cast("tuple[object, ...]", node)


def _capture_entries(node: object) -> tuple[list[tuple[object, object]] | list[object], list[object]]:
    if type(node) is dict:
        entries = list(dict.items(cast("dict[object, object]", node)))
        if any(not is_exact_atom(k) for k, _ in entries):
            raise TypeError("unsupported dict key")
        return entries, [v for _, v in entries if is_exact_container(v) and not is_empty_tuple(v)]
    items = list(cast("Sequence[object]", node))
    return items, [v for v in items if is_exact_container(v) and not is_empty_tuple(v)]


def _slot_value(val: object, memo: dict[int, object], pending: _Pending, slot: tuple[object, object]) -> object:
    if is_empty_tuple(val):
        return []
    if is_exact_container(val):
        return memo[id(val)]
    if is_exact_atom(val):
        return val
    pending.append((slot[0], slot[1], val))
    return None


def _populate_from_captured(nid: int, captured: object, memo: dict[int, object], pending: _Pending) -> None:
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
            text = str(val)
            if type(text) is not str:
                raise TypeError("non-exact str from __str__")
            str_cache[vid] = text
        if type(target) is dict:
            cast("dict[object, object]", target)[key] = text
        else:
            cast("list[object]", target)[cast("int", key)] = text


def snapshot_exact(root: object, max_depth: int, default_str: bool) -> object:
    """Фаза 1: копия точных контейнеров без user hooks. Фаза 2: одиночный str(val)."""
    if is_exact_atom(root):
        return root
    if not is_exact_container(root):
        pending_root: _Pending = [([None], 0, root)]
        _resolve_pending(pending_root, default_str)
        return cast("list[object]", pending_root[0][0])[0]
    memo: dict[int, object] = {}
    captured: dict[int, object] = {}
    active: set[int] = set()
    pending: _Pending = []
    stack: list[tuple[object, int, bool]] = [(root, 0, False)]
    while stack:
        node, depth, exiting = stack.pop()
        nid = id(node)
        if exiting:
            _populate_from_captured(nid, captured.pop(nid), memo, pending)
            active.remove(nid)
        elif nid in active or depth + 1 > max_depth:
            raise TypeError("cycle or depth limit")
        elif nid not in memo:
            entries, children = _capture_entries(node)
            memo[nid], captured[nid] = ({} if type(node) is dict else []), entries
            active.add(nid)
            stack.append((node, depth, True))
            stack.extend((c, depth + 1, False) for c in children)
    _resolve_pending(pending, default_str)
    return memo[id(root)]
