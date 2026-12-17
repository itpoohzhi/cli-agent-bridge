"""Zero-I/O RTL-сканер кандидатов закрытия кавычек и bounded tail-probe."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Set as AbstractSet
from dataclasses import dataclass
from typing import Final, cast

from core.tool_json_case6_guard import (
    Case6Ops,
    is_case6_sibling_absorption as _case6_guard,
)
from core.tool_json_repair_policy import DEFAULT_TOOL_JSON_REPAIR_POLICY, ToolJsonRepairPolicy

_MAX_EXTRA_BRACES: Final[int] = 16
_ESC_QUOTE_RE: Final[re.Pattern[str]] = re.compile(r'\\.|"')
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r'[\{\[\}\]:,]|"(?:[^"\\]|\\.)*"?')
_NON_WS_RE: Final[re.Pattern[str]] = re.compile(r"[^ \t\r\n]")
_KEY_COLON_RE: Final[re.Pattern[str]] = re.compile(r'("(?:[^"\\\n]|\\.)*")\s*:')
_ENVELOPE_KEYS: Final[frozenset[str]] = frozenset({"name", "arguments"})

LocatedBrokenValue = tuple[int, tuple[str, ...], str | None, frozenset[str], str | None]


@dataclass(frozen=True, slots=True)
class QuoteScanContext:
    """Контекст сбоя JSON-строки для RTL-поиска и верификации кандидатов."""

    value_start: int
    active_key: str | None
    prior_keys: frozenset[str]
    structural_open: str
    stack: tuple[str, ...]
    allowed_arg_keys: frozenset[str] | None
    parent_key: str | None = None
    in_arguments_scope: bool = True

    @property
    def seen_keys(self) -> frozenset[str]:
        return self.prior_keys if self.active_key is None else (self.prior_keys | {self.active_key})

    @property
    def effective_allowed_arg_keys(self) -> frozenset[str] | None:
        return self.allowed_arg_keys if self.in_arguments_scope else None


@dataclass(frozen=True, slots=True)
class QuoteCandidate:
    """Кандидат закрывающей кавычки JSON-строки."""

    pos: int
    close_ch: str
    sibling_key: str | None


@dataclass(slots=True)
class _Frame:
    container: str
    expect_key: bool
    keys: set[str]
    active_key: str | None = None
    parent_key: str | None = None

def reject_dup(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """`object_pairs_hook`, отклоняющий дубли ключей в JSON-объекте."""
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key: {key}")
        obj[key] = value
    return obj

def _allowed_tail(tail: str, obj: object) -> bool:
    return (not tail.strip(" \t\r\n")) or (
        isinstance(obj, dict) and 1 <= tail.count("}") <= _MAX_EXTRA_BRACES and not tail.strip(" \t\r\n}")
    )

def loads_no_dup(text: str) -> tuple[bool, object]:
    """Парсит JSON без дублей ключей (с допуском до `_MAX_EXTRA_BRACES` закрывающих `}`)."""
    try:
        return True, cast("object", json.loads(text, strict=False, object_pairs_hook=reject_dup))
    except (ValueError, RecursionError):
        body = text.lstrip()
        try:
            obj, end = cast("tuple[object, int]", json.JSONDecoder(strict=False, object_pairs_hook=reject_dup).raw_decode(body))
        except (ValueError, RecursionError):
            return False, None
        return (True, obj) if _allowed_tail(body[end:], obj) else (False, None)

def _step_quote(raw: str, pos: int, frames: list[_Frame]) -> tuple[LocatedBrokenValue | None, bool]:
    top = frames[-1]
    if top.container == "{" and top.expect_key:
        if len(raw) >= 2 and raw[-1] == '"':
            try:
                key = cast("object", json.loads(raw, strict=False))
            except ValueError:
                key = None
            if isinstance(key, str):
                if key in top.keys:
                    return None, False
                top.keys.add(key)
                top.active_key = key
        return None, True
    prior = frozenset(top.keys - ({top.active_key} if top.active_key is not None else set()))
    return (pos, tuple(f.container for f in frames), top.active_key, prior, top.parent_key), True

def locate_broken_value_string(text: str, err_pos: int, *, max_nesting_depth: int = 32) -> LocatedBrokenValue | None:
    """Находит `(value_start, stack, active_key, prior_keys, parent_key)` сломанной строки."""
    frames: list[_Frame] = []
    last_val: LocatedBrokenValue | None = None
    for m in _TOKEN_RE.finditer(text, 0, min(err_pos, len(text))):
        tok = m.group(0)
        if tok in "{[":
            if len(frames) >= max_nesting_depth:
                return None
            parent = frames[-1].active_key if frames and frames[-1].container == "{" else None
            frames.append(_Frame(tok, tok == "{", set(), parent_key=parent))
            last_val = None
        elif tok in "}]":
            if not frames:
                return None
            _ = frames.pop()
            last_val = None
        elif tok in ":,":
            if frames and frames[-1].container == "{":
                frames[-1].expect_key, frames[-1].active_key = tok == ",", (None if tok == "," else frames[-1].active_key)
            last_val = last_val if tok == "," else None
        elif frames:
            val, ok = _step_quote(tok, m.start(), frames)
            if not ok:
                return None
            last_val = val or last_val
    return last_val

def is_arguments_scope(
    stack: tuple[str, ...], parent_key: str | None, seen: frozenset[str], allowed_arg_keys: frozenset[str] | None,
) -> bool:
    """True только для объекта `arguments` (глубина 2 под `arguments` или голый dict аргументов)."""
    if not stack or stack[-1] != "{":
        return False
    if len(stack) == 2:
        return stack[0] == "{" and parent_key == "arguments"
    if len(stack) == 1:
        return (not (seen & _ENVELOPE_KEYS)) or (allowed_arg_keys is not None and bool(seen) and seen <= allowed_arg_keys)
    return False

def is_escaped_quote(text: str, pos: int, floor: int) -> bool:
    bs, k = 0, pos - 1
    while k >= floor and text[k] == "\\":
        bs, k = bs + 1, k - 1
    return (bs & 1) == 1

def prev_non_ws(text: str, pos: int, floor: int) -> int:
    k = min(pos, len(text)) - 1
    while k >= floor and text[k] in " \t\r\n":
        k -= 1
    return k

def classify_quote_boundary(text: str, pos: int, container: str) -> QuoteCandidate | None:
    m = _NON_WS_RE.search(text, pos + 1)
    if m is None:
        return None
    ch = text[m.start()]
    if container != "{":
        return QuoteCandidate(pos, ch, None) if ch in "]," else None
    if ch == "}":
        return QuoteCandidate(pos, "}", None)
    m2 = _NON_WS_RE.search(text, m.start() + 1) if ch == "," else None
    if m2 is None:
        return None
    if text[m2.start()] == "}":
        return QuoteCandidate(pos, ",", None)
    km = _KEY_COLON_RE.match(text, m2.start())
    try:
        key = cast("object", json.loads(km.group(1), strict=False)) if km else None
    except ValueError:
        key = None
    return QuoteCandidate(pos, ",", key) if isinstance(key, str) else None

def collect_close_candidates_rtl(text: str, ctx: QuoteScanContext, err_pos: int, *, max_candidates: int) -> list[QuoteCandidate] | None:
    """Собирает кандидатов закрытия справа налево со schema/prior-key pre-filter."""
    floor = ctx.value_start + 1
    min_pos, seen, allowed, container, end = max(floor, prev_non_ws(text, err_pos, floor)), ctx.seen_keys, ctx.effective_allowed_arg_keys, ctx.stack[-1], len(text)
    out: list[QuoteCandidate] = []
    while end > min_pos:
        pos = text.rfind('"', min_pos, end)
        if pos == -1:
            break
        end = pos
        if is_escaped_quote(text, pos, floor):
            continue
        cand = classify_quote_boundary(text, pos, container)
        if cand is None or (cand.sibling_key is not None and (cand.sibling_key in seen or (allowed and cand.sibling_key not in allowed))):
            continue
        out.append(cand)
        if len(out) > max_candidates:
            return None
    return out

def _extract_siblings(parsed: object, stack: tuple[str, ...]) -> frozenset[str]:
    cur: object = parsed
    for idx, ch in enumerate(stack[:-1]):
        if ch == "{" and isinstance(cur, dict):
            cur = cast("dict[str, object]", cur).get(f"__k{idx}__")
        elif ch == "[" and isinstance(cur, list) and cur:
            cur = cast("list[object]", cur)[0]
        else:
            return frozenset()
    return frozenset(cast("dict[str, object]", cur).keys() - {"__v__"}) if stack[-1] == "{" and isinstance(cur, dict) else frozenset()

def probe_tail(text: str, prefix: str, q: int, *, max_probe: int, remaining: int, decoder: json.JSONDecoder) -> tuple[bool, object, int, bool]:
    tail_len = len(text) - q
    sliced = tail_len > max_probe
    probe = prefix + (text[q : q + max_probe] if sliced else text[q:])
    try:
        obj, end = cast("tuple[object, int]", decoder.raw_decode(probe))
    except json.JSONDecodeError as exc:
        if sliced and (exc.pos >= len(probe) - 1 or "Unterminated string" in exc.msg):
            cost = len(prefix) + tail_len
            return (False, None, cost, True) if cost > remaining else (*loads_no_dup(prefix + text[q:]), cost, False)
        return False, None, max(exc.pos, 1), max(exc.pos, 1) > remaining
    except (ValueError, RecursionError):
        return False, None, len(probe), len(probe) > remaining
    if end > remaining:
        return False, None, end, True
    tail_start = q + (end - len(prefix))
    nxt = _NON_WS_RE.search(text, tail_start)
    ok = nxt is None or (text[nxt.start()] == "}" and _allowed_tail(text[tail_start:], obj))
    return ok, (obj if ok else None), end, False

def verify_close_candidates_bounded(text: str, ctx: QuoteScanContext, candidates: list[QuoteCandidate], *, policy: ToolJsonRepairPolicy) -> list[tuple[int, frozenset[str]]] | None:
    """Двухфазная ограниченная верификация кандидатов с tail-only бюджетом."""
    budget = max(len(text) * policy.verify_budget_multiplier, policy.max_verify_chars)
    spent, decoder = 0, json.JSONDecoder(strict=False, object_pairs_hook=reject_dup)
    valid: list[tuple[int, frozenset[str]]] = []
    for cand in candidates:
        ok, parsed, cost, over = probe_tail(text, ctx.structural_open, cand.pos, max_probe=policy.max_tail_probe_chars, remaining=budget - spent, decoder=decoder)
        spent += cost
        if over or spent > budget:
            return None
        if ok:
            valid.append((cand.pos, _extract_siblings(parsed, ctx.stack)))
    return valid

_CASE6_OPS: Final[Case6Ops] = Case6Ops(
    is_escaped=is_escaped_quote,
    prev_non_ws=prev_non_ws,
    classify_boundary=classify_quote_boundary,
    probe_tail=probe_tail,
    locate_broken=locate_broken_value_string,
    reject_dup=reject_dup,
)

def is_case6_sibling_absorption(text: str, ctx: QuoteScanContext, q_win: int, *, policy: ToolJsonRepairPolicy = DEFAULT_TOOL_JSON_REPAIR_POLICY) -> bool:
    """Проверяет поглощение сломанного соседнего поля (Case 6) и duplicate-key injection."""
    return _case6_guard(text, ctx, q_win, ops=_CASE6_OPS, policy=policy)

def _select_winner(valid: list[tuple[int, frozenset[str]]], seen: frozenset[str], allowed: frozenset[str] | None, req: frozenset[str] | None) -> int | None:
    if not valid or any(sib & seen for _q, sib in valid):
        return None
    if len(valid) == 1:
        return valid[0][0]
    req_fs = req or frozenset()
    wins = [] if allowed is None else [q for q, sib in valid if sib and sib <= allowed and req_fs <= (seen | sib) and all((s & allowed) < sib for q_o, s in valid if q_o != q)]
    return wins[0] if len(wins) == 1 else None

def repair_unescaped_json_quotes_core(
    text: str, *, allowed_arg_keys: AbstractSet[str] | None = None, required_arg_keys: AbstractSet[str] | None = None,
    max_candidates: int | None = None, policy: ToolJsonRepairPolicy = DEFAULT_TOOL_JSON_REPAIR_POLICY,
    escape_repair_fn: Callable[[str], str] | None = None,
) -> str | None:
    """Fail-closed ремонт неэкранированных `"` с RTL-поиском, tail-probe и Case 6 guard."""
    try:
        _ = cast("object", json.loads(text, strict=False))
        return None
    except json.JSONDecodeError as exc:
        err_pos, located = exc.pos, locate_broken_value_string(text, exc.pos, max_nesting_depth=policy.max_nesting_depth)
    except (ValueError, RecursionError):
        return None
    if located is None:
        return None
    val_start, stack, active_key, prior_keys, parent_key = located
    last = len(stack) - 1
    prefix = "".join(('{"__v__":"' if i == last else f'{{"__k{i}__":') if c == "{" else ('["' if i == last else "[") for i, c in enumerate(stack))
    allowed_fs, req_fs = (frozenset(allowed_arg_keys) if allowed_arg_keys is not None else None), (frozenset(required_arg_keys) if required_arg_keys is not None else None)
    seen = prior_keys if active_key is None else (prior_keys | {active_key})
    in_args = is_arguments_scope(stack, parent_key, seen, allowed_fs)
    eff_allowed, eff_req = (allowed_fs, req_fs) if in_args else (None, None)
    ctx = QuoteScanContext(val_start, active_key, prior_keys, prefix, stack, eff_allowed, parent_key, in_args)
    cands = collect_close_candidates_rtl(text, ctx, err_pos, max_candidates=policy.max_quote_candidates if max_candidates is None else max_candidates)
    valid = verify_close_candidates_bounded(text, ctx, cands, policy=policy) if cands else None
    q_win = _select_winner(valid, ctx.seen_keys, eff_allowed, eff_req) if valid else None
    if q_win is None or is_case6_sibling_absorption(text, ctx, q_win, policy=policy):
        return None
    body = _ESC_QUOTE_RE.sub(lambda m: m.group(0) if m.group(0)[0] == "\\" else '\\"', text[val_start + 1 : q_win])
    repaired = text[: val_start + 1] + body + text[q_win:]
    repaired = escape_repair_fn(repaired) if escape_repair_fn is not None else repaired
    return repaired if loads_no_dup(repaired)[0] else None
