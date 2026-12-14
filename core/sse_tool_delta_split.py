"""Split text and tool arguments by serialized UTF-8 SSE size, preserving text exactly."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import cast

from core.runtime_env import flag_enabled
from core.v2_sse import DEFAULT_MAX_EVENT_BYTES, DEFAULT_MAX_LINE_BYTES, SseLimits

SEMANTIC_DELTA_MAX_FRAME_BYTES = DEFAULT_MAX_LINE_BYTES

DEFAULT_FALLBACK_WIRE_CAP_BYTES = 256 * 1024
HARD_MAX_WIRE_CAP_BYTES = 1024 * 1024


class ToolDeltaLimitError(ValueError):
    """The serialized delta cannot fit the configured SSE budget."""


def semantic_tool_delta_enabled() -> bool:
    return flag_enabled("BRIDGE_SEMANTIC_TOOL_DELTA")


def resolve_fallback_wire_cap_bytes() -> int:
    raw = os.environ.get("BRIDGE_SSE_FALLBACK_MAX_BYTES", "").strip()
    cap = int(raw) if raw else DEFAULT_FALLBACK_WIRE_CAP_BYTES
    if cap <= 0:
        raise ValueError("BRIDGE_SSE_FALLBACK_MAX_BYTES must be positive")
    return min(cap, HARD_MAX_WIRE_CAP_BYTES)


def effective_wire_limits() -> SseLimits:
    """Share the wire FSM's configured line and fallback event budgets."""
    limits = SseLimits.from_env()
    cap = (
        resolve_fallback_wire_cap_bytes()
        if semantic_tool_delta_enabled()
        else DEFAULT_MAX_EVENT_BYTES
    )
    event = min(limits.max_event_bytes, cap)
    return SseLimits(min(limits.max_line_bytes, event), event)


def _frame(
    call: Mapping[str, object],
    arguments: str,
    build: Callable[[dict[str, object]], str],
) -> str:
    delta = dict(call)
    function = cast(Mapping[str, object], call["function"])
    delta["function"] = dict(function, arguments=arguments)
    return build({"tool_calls": [delta]})


def _fits(frame: str, cap: int) -> bool:
    return len(frame.encode("utf-8")) <= cap


def iter_text_delta_frames(
    channel: str,
    text: str,
    build_frame: Callable[[dict[str, object]], str],
    max_line_bytes: int,
    max_event_bytes: int,
) -> Iterator[tuple[str, str]]:
    """Split text by serialized UTF-8 size, preserving each emitted substring."""
    if channel not in ("content", "reasoning_content"):
        raise ValueError("invalid text delta channel")
    cap = min(max_line_bytes, max_event_bytes, SEMANTIC_DELTA_MAX_FRAME_BYTES)
    single = build_frame({channel: text})
    if _fits(single, cap):
        yield single, text
        return
    position = 0
    while position < len(text):
        lo, hi = 0, min(len(text) - position, cap)
        best = ""
        while lo < hi:
            mid = (lo + hi + 1) // 2
            frame = build_frame({channel: text[position:position + mid]})
            if _fits(frame, cap):
                lo, best = mid, frame
            else:
                hi = mid - 1
        if lo == 0:
            raise ToolDeltaLimitError("SSE_LIMIT_EXCEEDED: no room for text delta character")
        yield best, text[position:position + lo]
        position += lo
    if not text:
        raise ToolDeltaLimitError("SSE_LIMIT_EXCEEDED: no room for text delta character")


def _slice_frame(
    arguments: str,
    call: Mapping[str, object],
    build: Callable[[dict[str, object]], str],
    cap: int,
) -> tuple[str, int]:
    lo, hi = 0, min(len(arguments), cap)
    empty = _frame(call, "", build)
    if not _fits(empty, cap):
        raise ToolDeltaLimitError(
            "SSE_LIMIT_EXCEEDED: tool metadata exceeds frame limit"
        )
    best = empty
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = _frame(call, arguments[:mid], build)
        if _fits(candidate, cap):
            lo, best = mid, candidate
        else:
            hi = mid - 1
    return best, lo


def iter_tool_call_delta_frames(
    calls: Sequence[Mapping[str, object]],
    build_frame: Callable[[dict[str, object]], str],
    max_line_bytes: int,
    max_event_bytes: int,
) -> Iterator[str]:
    """The full frame fits both budgets, including envelope, escaping and separators."""
    cap = min(max_line_bytes, max_event_bytes, SEMANTIC_DELTA_MAX_FRAME_BYTES)
    for ordinal, call in enumerate(calls):
        function = call.get("function", {})
        if not isinstance(function, Mapping):
            raise ValueError("tool function must be a mapping")
        function = cast(Mapping[str, object], function)
        arguments = function.get("arguments", "")
        if not isinstance(arguments, str):
            raise ValueError("tool arguments must be a string")
        index = call.get("index", ordinal)
        first: dict[str, object] = {
            "index": index,
            "id": call.get("id", ""),
            "type": "function",
            "function": {"name": function.get("name", "")},
        }
        frame, consumed = _slice_frame(arguments, first, build_frame, cap)
        yield frame
        position = consumed
        continuation: dict[str, object] = {"index": index, "function": {}}
        while position < len(arguments):
            frame, consumed = _slice_frame(
                arguments[position : position + cap], continuation, build_frame, cap
            )
            if consumed == 0:
                raise ToolDeltaLimitError(
                    "SSE_LIMIT_EXCEEDED: no room for argument character"
                )
            yield frame
            position += consumed
