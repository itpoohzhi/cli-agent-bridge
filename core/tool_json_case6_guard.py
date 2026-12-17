"""Zero-I/O fail-closed Case 6 guard: защита от поглощения сломанных sibling-полей."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Protocol, cast

from core.tool_json_repair_policy import DEFAULT_TOOL_JSON_REPAIR_POLICY, ToolJsonRepairPolicy

_CASE6_STOP_CHARS: Final[str] = ")]};:"
_SLICE_BOUNDARY_MARGIN: Final[int] = 6

LocatedValue = tuple[int, tuple[str, ...], str | None, frozenset[str], str | None]


class Case6Context(Protocol):
    """Минимальный контракт контекста сканирования для Case 6 guard."""

    @property
    def value_start(self) -> int: ...

    @property
    def seen_keys(self) -> frozenset[str]: ...

    @property
    def structural_open(self) -> str: ...

    @property
    def stack(self) -> tuple[str, ...]: ...

    @property
    def effective_allowed_arg_keys(self) -> frozenset[str] | None: ...


class CandidateLike(Protocol):
    @property
    def sibling_key(self) -> str | None: ...


class LocateBrokenFn(Protocol):
    def __call__(self, text: str, err_pos: int, *, max_nesting_depth: int = 32) -> LocatedValue | None: ...


class ProbeTailFn(Protocol):
    def __call__(
        self, text: str, prefix: str, q: int, *, max_probe: int, remaining: int, decoder: json.JSONDecoder
    ) -> tuple[bool, object, int, bool]: ...


@dataclass(frozen=True, slots=True)
class Case6Ops:
    """Чистые примитивы сканера, передаваемые в Case 6 guard без циклических импортов."""

    is_escaped: Callable[[str, int, int], bool]
    prev_non_ws: Callable[[str, int, int], int]
    classify_boundary: Callable[[str, int, str], CandidateLike | None]
    probe_tail: ProbeTailFn
    locate_broken: LocateBrokenFn
    reject_dup: Callable[[list[tuple[str, object]]], dict[str, object]]


def _is_truncated_decode_error(exc: json.JSONDecodeError, probe_len: int) -> bool:
    """True, если ошибка разбора могла возникнуть из-за усечения среза tail-probe."""
    return "Unterminated string" in exc.msg or exc.pos >= probe_len - _SLICE_BOUNDARY_MARGIN


def _match_case6_decode_error(
    probe: str, exc: json.JSONDecodeError, prefix_len: int, sib_key: str,
    allowed: frozenset[str] | None, max_depth: int, ops: Case6Ops,
) -> bool:
    """Проверяет, указывает ли ошибка разбора на сломанную JSON-строку sibling-поля."""
    if not (prefix_len < exc.pos < len(probe)):
        return False
    loc = ops.locate_broken(probe, exc.pos, max_nesting_depth=max_depth)
    if loc is None:
        return False
    sib_start, _stack, broken_key, _prior, _parent = loc
    if broken_key != sib_key and not (allowed and broken_key in allowed):
        return False
    first_close = ops.prev_non_ws(probe, exc.pos, sib_start + 1)
    if first_close <= sib_start or probe[first_close] != '"':
        return False
    gap = probe[first_close + 1 : exc.pos]
    return (
        "\n" not in gap
        and "\r" not in gap
        and not probe.startswith(("\\n", "\\r"), exc.pos)
        and probe[exc.pos] not in _CASE6_STOP_CHARS
    )


def _probe_case6_full_fallback(
    text: str, prefix: str, q_mid: int, sib_key: str, *,
    allowed: frozenset[str] | None, max_depth: int, decoder: json.JSONDecoder, remaining: int, ops: Case6Ops,
) -> tuple[bool, int]:
    """Bounded fallback-проверка Case 6 на полном `prefix + text[q_mid:]`."""
    full_cost = len(prefix) + (len(text) - q_mid)
    if full_cost > remaining:
        return True, full_cost
    full_probe = prefix + text[q_mid:]
    try:
        _, end = cast("tuple[object, int]", decoder.raw_decode(full_probe))
        return end > remaining, full_cost
    except json.JSONDecodeError as exc:
        return _match_case6_decode_error(full_probe, exc, len(prefix), sib_key, allowed, max_depth, ops), full_cost
    except RecursionError:
        return True, full_cost
    except ValueError:
        return False, full_cost


def _is_case6_probe(
    text: str, ctx: Case6Context, q_mid: int, sib_key: str, *,
    policy: ToolJsonRepairPolicy, decoder: json.JSONDecoder, remaining: int, ops: Case6Ops,
) -> tuple[bool, int]:
    """Проверяет Case 6 для `q_mid`; возвращает `(detected_or_fail_closed, cost)`."""
    prefix, tail_len = ctx.structural_open, len(text) - q_mid
    sliced = tail_len > policy.max_tail_probe_chars
    probe = prefix + (text[q_mid : q_mid + policy.max_tail_probe_chars] if sliced else text[q_mid:])
    allowed = ctx.effective_allowed_arg_keys
    try:
        _, end = cast("tuple[object, int]", decoder.raw_decode(probe))
        return end > remaining, end
    except json.JSONDecodeError as exc:
        if sliced and _is_truncated_decode_error(exc, len(probe)):
            return _probe_case6_full_fallback(
                text, prefix, q_mid, sib_key, allowed=allowed,
                max_depth=policy.max_nesting_depth, decoder=decoder, remaining=remaining, ops=ops,
            )
        cost = max(exc.pos, 1)
        if cost > remaining:
            return True, cost
        return _match_case6_decode_error(probe, exc, len(prefix), sib_key, allowed, policy.max_nesting_depth, ops), cost
    except RecursionError:
        return True, len(probe)
    except ValueError:
        return False, len(probe)


def is_case6_sibling_absorption(
    text: str, ctx: Case6Context, q_win: int, *,
    ops: Case6Ops, policy: ToolJsonRepairPolicy = DEFAULT_TOOL_JSON_REPAIR_POLICY,
) -> bool:
    """Проверяет поглощение сломанного соседнего поля (Case 6) и duplicate-key injection."""
    if ctx.stack[-1] != "{":
        return False
    floor, seen, allowed = ctx.value_start + 1, ctx.seen_keys, ctx.effective_allowed_arg_keys
    decoder = json.JSONDecoder(strict=False, object_pairs_hook=ops.reject_dup)
    budget = max(len(text) * policy.verify_budget_multiplier, policy.max_verify_chars)
    spent, pos = 0, floor
    while (q_mid := text.find('"', pos, q_win)) != -1:
        pos = q_mid + 1
        cand = None if ops.is_escaped(text, q_mid, floor) else ops.classify_boundary(text, q_mid, "{")
        if cand is None or cand.sibling_key is None:
            continue
        if cand.sibling_key in seen:
            ok, _o, cost, over = ops.probe_tail(
                text, ctx.structural_open, q_mid,
                max_probe=policy.max_tail_probe_chars, remaining=budget - spent, decoder=decoder,
            )
            spent += cost
            if ok or over or spent > budget:
                return True
        elif policy.case6_sibling_guard_enabled and (not allowed or cand.sibling_key in allowed):
            detected, cost = _is_case6_probe(
                text, ctx, q_mid, cand.sibling_key, policy=policy, decoder=decoder, remaining=budget - spent, ops=ops,
            )
            spent += cost
            if detected or spent > budget:
                return True
    return False
