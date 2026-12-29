"""Однократное автопродолжение хода Codex при раннем завершении в фазе commentary."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any, Final, Protocol, cast

from core.stdio_resident.codex_commentary_policy import (
    extract_commentary_decision,
    read_commentary_mode,
)
from core.stdio_resident.protocol_driver import DecodedChunk

COMMENTARY_CONTINUE_PROMPT: Final[str] = (
    "Continue and complete the task: either call an external tool or provide the final answer."
)
_MAX_CONTINUATIONS: Final[int] = 1


class _TurnEncoder(Protocol):
    def encode_turn(
        self, prompt: str, turn_context: Mapping[str, Any] | None = None
    ) -> bytes: ...


class _TurnInputWriter(Protocol):
    def __call__(
        self, handle: Any, payload: bytes, cancel_event: threading.Event | None
    ) -> object: ...


def _is_cancelled(turn_ctx: Mapping[str, object]) -> bool:
    cancel_ev = turn_ctx.get("cancel_event")
    is_set = getattr(cancel_ev, "is_set", None)
    return callable(is_set) and bool(is_set())


def should_dispatch_commentary_continuation(
    chunk: DecodedChunk,
    *,
    continuations_sent: int,
    has_tool_calls: bool,
    cancelled: bool,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Проверяет условия однократного автопродолжения после commentary terminal."""
    if read_commentary_mode(env) != "enforce" or continuations_sent >= _MAX_CONTINUATIONS:
        return False
    if has_tool_calls or cancelled or chunk.tool_calls or chunk.is_tool_stop:
        return False
    if not chunk.is_terminal or chunk.error:
        return False
    decision = extract_commentary_decision(chunk)
    return (
        decision is not None
        and decision.get("action") == "continue_once"
        and decision.get("should_continue") is True
    )


def strip_terminal_for_continuation(chunk: DecodedChunk) -> DecodedChunk:
    """Снимает terminal-флаг перед продолжением без мутации исходных словарей."""
    raw_copy: dict[str, Any] = dict(chunk.raw) if isinstance(chunk.raw, Mapping) else {}
    prev_prov = raw_copy.get("_bridge_provenance")
    prov_copy: dict[str, object] = (
        dict(cast(Mapping[str, object], prev_prov)) if isinstance(prev_prov, Mapping) else {}
    )
    prov_copy["commentary_continued"] = True
    raw_copy["_bridge_provenance"] = prov_copy
    return replace(chunk, is_terminal=False, raw=raw_copy)


def stream_with_commentary_continuation(
    driver: _TurnEncoder,
    handle: Any,
    prompt: str,
    turn_ctx: dict[str, Any],
    stream_factory: Callable[[dict[str, Any]], Iterator[DecodedChunk]],
    on_dispatched: Callable[[], None],
    write_fn: _TurnInputWriter,
    *,
    env: Mapping[str, str] | None = None,
) -> Iterator[DecodedChunk]:
    """Оборачивает стрим хода и при необходимости отправляет ровно одно продолжение."""
    _ = prompt
    continuations_sent = 0
    has_tool_calls = False
    current_ctx = turn_ctx
    while True:
        continued = False
        for chunk in stream_factory(current_ctx):
            has_tool_calls |= bool(chunk.tool_calls or chunk.is_tool_stop)
            if should_dispatch_commentary_continuation(
                chunk,
                continuations_sent=continuations_sent,
                has_tool_calls=has_tool_calls,
                cancelled=_is_cancelled(current_ctx),
                env=env,
            ):
                continuations_sent += 1
                yield strip_terminal_for_continuation(chunk)
                cont_ctx: dict[str, Any] = {**turn_ctx, "_commentary_continuation": True}
                cancel_ev = cast(threading.Event | None, cont_ctx.get("cancel_event"))
                _ = write_fn(handle, driver.encode_turn(COMMENTARY_CONTINUE_PROMPT, cont_ctx), cancel_ev)
                on_dispatched()
                current_ctx = cont_ctx
                continued = True
                break
            yield chunk
        if not continued:
            break
