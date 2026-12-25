"""Passthrough transport facts delegated to the universal terminal classifier."""

# pyright: strict
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol, cast

from core.telemetry_hooks import telemetry_usage
from core.turn_terminal_facts import TurnTerminalFacts, classify_turn_terminal_outcome
from core.usage_fields import extract_reasoning_tokens, normalize_usage_fields

_LOG = logging.getLogger(__name__)

# A terminal filter/length must never be masked by a later "stop" reported on a
# different choice index of the same multi-choice turn (stream and non-stream).
_PRIORITY_FINISH_REASONS = (
    "content_filter",
    "response_filter",
    "length",
    "tool_calls",
    "stop",
)

@dataclass(slots=True)
class _ToolAcc:
    """Per-index tool call accumulator: name plus argument fragments until valid."""

    name: str = ""
    args: list[str] = field(default_factory=list)
    arg_bytes: int = 0
    valid: bool | None = None

def _limit(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get("BRIDGE_TERMINAL_" + name, str(default))))
    except ValueError:
        return default


@dataclass(slots=True)
class TerminalCapture:
    """Stream observations; retains tool-call arguments only, never response text."""

    malformed_tools: bool = False
    content_seen: bool = False
    reasoning_seen: bool = False
    tools_seen: bool = False
    # Defaults mirror bounded transport storage; all budgets are configurable.
    max_tool_indices: int = field(default_factory=lambda: _limit("MAX_TOOL_INDICES", 512))
    max_finish_indices: int = field(default_factory=lambda: _limit("MAX_FINISH_INDICES", 512))
    max_argument_bytes: int = field(default_factory=lambda: _limit("MAX_ARGUMENT_BYTES", 1048576))
    max_total_bytes: int = field(default_factory=lambda: _limit("MAX_TOTAL_BYTES", 8388608))
    max_fragments: int = field(default_factory=lambda: _limit("MAX_FRAGMENTS", 65536))
    buffered_bytes: int = 0
    fragments: int = 0
    valid_tool_count: int = 0
    tool_calls_by_index: dict[tuple[int, int], _ToolAcc] = field(default_factory=dict)
    finish_reasons: dict[int, str] = field(default_factory=dict)

class StreamTerminal(Protocol):
    terminal_capture: TerminalCapture
    finish_reason: str | None
    terminal_outcome: str | None
    useful_output_seen: bool
    last_chunk: dict[str, object] | None
    last_usage: dict[str, object] | None
    tool_calls_published: int

def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, Mapping) else {}

def _index(item: Mapping[str, object], default: int = 0) -> int:
    raw = item.get("index")
    return raw if isinstance(raw, int) else default

def is_terminal_error_event(raw: bytes, chunk: Mapping[str, object]) -> bool:
    """Return True when raw SSE carries a terminal `event: error` payload."""
    return (
        re.search(rb"(?m)^event:\s*error\s*$", raw) is not None
        and _mapping(chunk.get("error")).get("terminal") is True
    )

def _has_nonempty_text(value: object) -> bool:
    """True iff a plain string or a content-block list carries real text."""
    if isinstance(value, str):
        return bool(value.strip())
    if not isinstance(value, (list, tuple)):
        return False
    texts = (_mapping(item).get("text") for item in cast(Sequence[object], value))
    return any(isinstance(t, str) and bool(t.strip()) for t in texts)

def _sequence(value: object) -> Sequence[object]:
    if isinstance(value, (list, tuple)):
        return cast(Sequence[object], value)
    return ()

def _choices(payload: Mapping[str, object]) -> list[Mapping[str, object]]:
    return [_mapping(choice) for choice in _sequence(payload.get("choices"))]

def _usage(payload: Mapping[str, object]) -> dict[str, object] | None:
    for raw in (payload.get("usage"), *(c.get("usage") for c in _choices(payload))):
        if isinstance(raw, Mapping) and normalize_usage_fields(cast(Mapping[str, object], raw))["usage_present"]:
            return dict(cast(Mapping[str, object], raw))
    return None

def _classifier_usage(usage: Mapping[str, object] | None) -> dict[str, object]:
    normalized = dict(usage or {})
    reasoning = extract_reasoning_tokens(normalized)
    if reasoning is not None:
        normalized["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    if "completion_tokens" not in normalized and "output_tokens" in normalized:
        normalized["completion_tokens"] = normalized["output_tokens"]
    return normalized

def _classify(
    choice: Mapping[str, object], usage: Mapping[str, object] | None
) -> TurnTerminalFacts:
    normalized = _classifier_usage(usage)
    facts = classify_turn_terminal_outcome([{"choices": [choice], "usage": normalized}])
    delta = _mapping(choice.get("delta"))
    if (
        facts.finish_reason == "length"
        and (facts.reasoning_tokens or 0) > 0
        and not _has_nonempty_text(delta.get("content"))
        and not delta.get("tool_calls")
    ):
        # A commit already rendered to the client (reasoning text streamed out)
        # must never be replayed, even when the turn is reclassified here.
        already_committed = _has_nonempty_text(delta.get("reasoning_content"))
        outcome, safe = "reasoning_budget_exhausted", not already_committed
        return replace(facts, outcome=outcome, replay_safe=safe)
    return facts

def _pick_finish_reason(
    reasons: Mapping[int, str], fallback: str | None = None
) -> str | None:
    """Priority: content/response_filter > length > tool_calls > stop > others."""
    for candidate in _PRIORITY_FINISH_REASONS:
        if candidate in reasons.values():
            return candidate
    if fallback is not None:
        return fallback
    return list(reasons.values())[-1] if reasons else None

def _acc_valid(acc: _ToolAcc) -> bool:
    """Named call whose arguments are a complete JSON object."""
    args = "".join(acc.args)
    if not acc.name or not args.rstrip().endswith("}"):
        return False
    try:
        return isinstance(cast(object, json.loads(args)), dict)
    except (ValueError, RecursionError):
        return False

def _merge_tool_calls(state: TerminalCapture, entries: Sequence[object], choice_index: int) -> None:
    """Fold `delta.tool_calls` fragments into per-index accumulators."""
    for entry in entries:
        if not isinstance(entry, Mapping):
            state.malformed_tools = True
            continue
        item = cast(Mapping[str, object], entry)
        key = (choice_index, _index(item))
        if state.malformed_tools:
            continue
        if key not in state.tool_calls_by_index:
            if len(state.tool_calls_by_index) >= state.max_tool_indices:
                state.malformed_tools = True
                continue
            state.tool_calls_by_index[key] = _ToolAcc()
        acc = state.tool_calls_by_index[key]
        raw_function = item.get("function")
        if raw_function is not None and not isinstance(raw_function, Mapping):
            state.malformed_tools = True
            continue
        function = _mapping(cast(object, raw_function))
        name, args = function.get("name"), function.get("arguments")
        if any(v is not None and not isinstance(v, str) for v in (name, args)):
            state.malformed_tools = True
            continue
        size = sum(len(v.encode("utf-8")) for v in (name, args) if isinstance(v, str))
        if (acc.arg_bytes + size > state.max_argument_bytes
                or state.buffered_bytes + size > state.max_total_bytes
                or state.fragments >= state.max_fragments):
            state.malformed_tools = True
            continue
        state.buffered_bytes += size
        acc.arg_bytes += size
        state.fragments += 1
        if isinstance(name, str) and name:
            acc.name = name
        if isinstance(args, str) and args:
            acc.args.append(args)
        acc.valid = None


def _observe_choice(
    outcome: StreamTerminal, choice: Mapping[str, object], native_tools: bool
) -> None:
    state = outcome.terminal_capture
    delta = _mapping(choice.get("delta"))
    state.content_seen |= _has_nonempty_text(delta.get("content"))
    state.reasoning_seen |= _has_nonempty_text(delta.get("reasoning_content"))
    state.tools_seen |= bool(delta.get("tool_calls"))
    raw_calls = delta.get("tool_calls")
    if raw_calls is not None and not isinstance(raw_calls, (list, tuple)):
        state.malformed_tools = True
    elif native_tools and raw_calls:
        _merge_tool_calls(state, _sequence(cast(object, raw_calls)), _index(choice))
    reason = choice.get("finish_reason")
    if isinstance(reason, str) and reason:
        if _index(choice) not in state.finish_reasons and len(state.finish_reasons) >= state.max_finish_indices:
            state.malformed_tools = True
            return
        state.finish_reasons[_index(choice)] = reason
        outcome.finish_reason = _pick_finish_reason(state.finish_reasons, reason)

def observe_stream(
    outcome: StreamTerminal, chunk: Mapping[str, object], *, native_tools: bool = False
) -> None:
    """Observe before transport filtering can raise or mutate the chunk."""
    for choice in _choices(chunk):
        _observe_choice(outcome, choice, native_tools)
    usage = _usage(chunk)
    if usage is not None and normalize_usage_fields(usage)["usage_present"]:
        outcome.last_usage = _merge_usage(outcome.last_usage or {}, usage)
    if outcome.finish_reason is not None:
        last = outcome.last_chunk or {}
        outcome.last_chunk = {**last, "finish_reason": outcome.finish_reason}

def _merge_usage(old: Mapping[str, object], new: Mapping[str, object]) -> dict[str, object]:
    result = dict(old)
    for key, value in new.items():
        previous = result.get(key)
        if isinstance(value, Mapping):
            result[key] = _merge_usage(_mapping(previous), cast(Mapping[str, object], value))
        elif value not in (None, 0, "", False):
            result[key] = value
    return result


def _complete_calls(state: TerminalCapture) -> bool:
    for acc in state.tool_calls_by_index.values():
        if acc.valid is None:
            acc.valid = _acc_valid(acc)
    state.valid_tool_count = sum(bool(acc.valid) for acc in state.tool_calls_by_index.values())
    return bool(state.tool_calls_by_index) and not state.malformed_tools and all(
        acc.valid for acc in state.tool_calls_by_index.values()
    )

def stream_facts(outcome: StreamTerminal) -> TurnTerminalFacts:
    """Summarize already validated/published tools without buffering their JSON."""
    state = getattr(outcome, "terminal_capture", TerminalCapture())
    delta: dict[str, object] = {}
    if state.content_seen:
        delta["content"] = "observed"
    if state.reasoning_seen:
        delta["reasoning_content"] = "observed"
    complete = _complete_calls(state)
    published = getattr(outcome, "tool_calls_published", 0) or state.valid_tool_count
    if complete:
        # Only when EVERY observed index is a complete, valid call may it stand
        # in as proof of a useful turn; one truncated sibling fails the turn.
        delta["tool_calls"] = [{"function": {"name": "published", "arguments": "{}"}}]
    elif state.tools_seen or published or state.malformed_tools:
        # Relay publication counts are not structural proof: an unconfirmed or
        # incomplete call must stay a classifier-visible stub so the fail-closed
        # classifier marks it unfinished (replay_safe=False, not a success).
        delta["tool_calls"] = [{"function": {"name": "", "arguments": ""}}]
    facts = _classify(
        {"delta": delta, "finish_reason": None if getattr(outcome, "error_emitted", False) else getattr(outcome, "finish_reason", None)},
        getattr(outcome, "last_usage", None),
    )
    outcome.terminal_outcome = facts.outcome
    outcome.useful_output_seen = facts.useful_output_seen
    return replace(facts, tool_call_count=published or int(state.tools_seen))

def _publish(
    handler: object, facts: TurnTerminalFacts, usage: Mapping[str, object] | None
) -> None:
    """Optional telemetry hooks must not become a response failure."""
    try:
        telemetry_usage(handler, usage)
    except Exception:
        _LOG.debug("passthrough telemetry hook failed", exc_info=True)
    try:
        hook = getattr(handler, "_telemetry_meta", None)
        if callable(hook):
            _ = hook(
                finish_reason=facts.finish_reason,
                terminal_outcome=facts.outcome,
                useful_output_seen=facts.useful_output_seen,
            )
    except Exception:
        _LOG.debug("passthrough telemetry hook failed", exc_info=True)

def publish_stream(handler: object, outcome: StreamTerminal) -> None:
    _publish(handler, stream_facts(outcome), getattr(outcome, "last_usage", None))

def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    return "".join(t for b in _sequence(value) if isinstance(t := _mapping(b).get("text"), str))

def _aggregate_choices(choices: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Deterministically (by `index`) merge all choices into one terminal choice."""
    order = sorted(enumerate(choices), key=lambda p: (_index(p[1], p[0]), p[0]))
    ordered = [choice for _, choice in order]
    msgs = [_mapping(c.get("message")) or _mapping(c.get("delta")) for c in ordered]

    def joined(key: str) -> str:
        return "".join(_text(m.get(key)) for m in msgs)

    raw_calls = [c for m in msgs for c in _sequence(m.get("tool_calls"))]
    calls = [{**_mapping(c), "index": i} for i, c in enumerate(raw_calls)]
    reasons = {
        i: r for i, c in enumerate(ordered) if isinstance(r := c.get("finish_reason"), str)
    }
    delta: dict[str, object] = {
        "content": joined("content"),
        "reasoning_content": joined("reasoning_content"),
        "tool_calls": calls,
    }
    return {"delta": delta, "finish_reason": _pick_finish_reason(reasons)}

def publish_body(handler: object, body: bytes) -> TurnTerminalFacts | None:
    """Accept JSON completions, including the result of SSE aggregation."""
    try:
        payload = _mapping(cast(object, json.loads(body)))
    except (ValueError, UnicodeError, RecursionError):
        return None
    choices = _choices(payload)
    if not choices:
        return None
    usage = _usage(payload)
    facts = _classify(_aggregate_choices(choices), usage)
    _publish(handler, facts, usage)
    return facts

def published_call_count(calls: object) -> int:
    """Preserve the relay's existing trusted publication counter."""
    if not isinstance(calls, list):
        return 0
    return sum(bool(_mapping(call).get("id")) for call in cast(list[object], calls))
