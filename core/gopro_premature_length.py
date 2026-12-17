"""Pure pre-commit SSE guard and callback-driven attempt orchestration.

Each transition returns a new frozen guard: no transport, environment or I/O.
Only short reasoning-only length finishes are discarded, after final usage.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import cast

from core.gopro_errors import GoProUpstreamError, upstream_premature_length
from core.gopro_limits import GoProLimits

__all__ = ["PrematureLengthGuard", "guard_for_payload", "run_guarded_exchange"]


def _mapping(value: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else {}


def _choices(payload: Mapping[str, object]) -> list[Mapping[str, object]]:
    raw = payload.get("choices")
    return [_mapping(item) for item in cast("list[object]", raw)] if isinstance(raw, list) else []


@dataclass(frozen=True, slots=True)
class PrematureLengthGuard:
    """Immutable configuration and per-attempt state; feed returns (state, output)."""

    enabled: bool
    buffer_max_chars: int
    max_completion_tokens: int
    requested_max_tokens: int
    committed: bool = False
    reasoning_chars: int = int()
    content_seen: bool = False
    tool_calls_seen: bool = False
    saw_length_finish: bool = False
    pending: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return self.enabled and self.requested_max_tokens > self.max_completion_tokens

    def _observe_choice(self, choice: Mapping[str, object]) -> PrematureLengthGuard:
        delta = _mapping(choice.get("delta"))
        reasoning = delta.get("reasoning_content", delta.get("reasoning"))
        chars = self.reasoning_chars + (len(reasoning) if isinstance(reasoning, str) else int())
        content = self.content_seen or bool(delta.get("content"))
        tools = self.tool_calls_seen or bool(delta.get("tool_calls"))
        finish = choice.get("finish_reason")
        commit = content or tools or chars > self.buffer_max_chars or (finish is not None and finish != "length")
        return replace(self, reasoning_chars=chars, content_seen=content, tool_calls_seen=tools,
                       committed=self.committed or commit,
                       saw_length_finish=self.saw_length_finish or finish == "length")

    def _observe_frame(self, frame: str) -> PrematureLengthGuard:
        state = self
        for line in frame.split("\n"):
            if not line.startswith("data:"):
                continue
            data = line.removeprefix("data:").strip()
            if data == "[DONE]":
                continue
            payload = _mapping(cast("object", json.loads(data)))
            if "error" in payload:
                return replace(state, committed=True)
            for choice in _choices(payload):
                state = state._observe_choice(choice)
        return state

    def feed(self, frames: list[str]) -> tuple[PrematureLengthGuard, list[str]]:
        """Preserve frame order; commit on content/tools/error or sufficient reasoning."""
        if self.committed or not self.active:
            return replace(self, committed=True), frames
        state, output = self, list[str]()
        for frame in frames:
            if state.committed:
                output.append(frame)
                continue
            state = replace(state, pending=(*state.pending, frame))._observe_frame(frame)
            if state.committed:
                output.extend(state.pending)
                state = replace(state, pending=())
        return state, output

    def finalize(self, usage: Mapping[str, object] | None) -> tuple[list[str], bool]:
        """Return (remaining frames, triggered); discard only before commit."""
        count = usage.get("completion_tokens") if usage is not None else None
        completion = count if isinstance(count, int) and not isinstance(count, bool) else None
        triggered = (
            self.active and not self.committed and self.saw_length_finish
            and not self.content_seen and not self.tool_calls_seen
            and self.reasoning_chars <= self.buffer_max_chars
            and (completion is None or completion <= self.max_completion_tokens)
        )
        return ([], True) if triggered else (list(self.pending), False)


def run_guarded_exchange(
    attempt: Callable[[], bool], max_retries: int,
    client_gone: Callable[[], bool], on_retry: Callable[[int, int], None],
) -> None:
    """Retry discarded attempts only; effects belong to the supplied callbacks."""
    # The initial attempt is structural, not an operational limit.
    for number, _ in enumerate((None, *range(max_retries)), start=int(True)):
        if client_gone():
            return
        if not attempt() or client_gone():
            return
        if number > max_retries:
            raise GoProUpstreamError(upstream_premature_length())
        on_retry(number, max_retries)


def guard_for_payload(enabled: bool, limits: GoProLimits, payload: bytes) -> PrematureLengthGuard:
    """Use the effective token budget encoded by either supported wire protocol."""
    body = _mapping(cast("object", json.loads(payload)))
    options = _mapping(body.get("model_options", body))
    requested = options.get("max_tokens")
    if isinstance(requested, bool) or not isinstance(requested, int) or requested <= int():
        raise ValueError("gopro_requested_max_tokens_invalid")
    return PrematureLengthGuard(enabled, limits.premature_length_buffer_max_chars,
                                limits.premature_length_max_completion_tokens, requested)
