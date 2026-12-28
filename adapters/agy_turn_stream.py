"""Sequence one AGY turn: a single reasoning source behind a content barrier."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from threading import Event, Lock
from typing import cast, final

from adapters.agy_live_bridge import build_agy_live_bridge
from adapters.agy_reasoning_runner import AgyReasoningRunner
from core.agy_reasoning_flags import SqliteReasoningFlagDecision
from core.agy_reasoning_fsm import EmitReasoningDelta, ExtendSlidingWindow, FsmEffect
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import (
    BackendProtocolError,
    StreamSink,
    TurnContext,
    TurnResult,
    Usage,
)
from core.backend_routing_models import TurnEvent
from core.request_id import current_request_id
from core.stdio_resident.disconnect_guard import (
    CLIENT_DISCONNECTED_CODE,
    is_client_disconnected_error,
    raise_client_disconnected,
)
from core.stdio_resident.runtime_types import ResidentStreamError
from core.turn_usage import UsageUpdate
from core.turn_usage_accumulator import UsageAccumulator
from core.turn_usage_result import make_turn_result, turn_usage_to_legacy

__all__ = ("AgyTurnStream", "TurnStreamOptions")

_Writer = StreamSink | Callable[[str, str], object]


@dataclass(frozen=True, slots=True)
class TurnStreamOptions:
    """Hooks of one attempt. The defaults keep the stdout-only behaviour."""

    sqlite_lane: bool = False
    mark_emitted: Callable[[], None] | None = None
    extend_deadline: Callable[[float], None] | None = None
    policy_eval: Callable[[], SqliteReasoningFlagDecision] | None = None
    runner: AgyReasoningRunner | None = None
    turn_policy: AgyTurnPolicy | None = None


@final
class AgyTurnStream:
    """Deltas of one turn, sent directly or through LiveToolStreamBridge.

    The turn owner calls the delta methods, the runner thread only enters
    handle_runner_effects, any thread may call cancel_hard. _stream_lock
    serializes writes and is never held around runner or deadline calls."""

    def __init__(
        self,
        ctx: TurnContext,
        sse_writer: _Writer | None = None,
        *,
        options: TurnStreamOptions | None = None,
        writer: _Writer | None = None,
    ) -> None:
        # The former runtime._TurnStream accepted the keyword writer.
        if writer is not None and sse_writer is not None:
            raise TypeError("Pass only one of writer and sse_writer")
        self._ctx = ctx
        self.req_id: str = str(
            getattr(ctx, "rid", "") or getattr(ctx, "req_id", "") or current_request_id.get() or ""
        )
        self._writer = sse_writer if writer is None else writer
        self._options = options or TurnStreamOptions()
        self.turn_policy: AgyTurnPolicy | None = self._options.turn_policy
        self._runner = self._options.runner
        self._texts: list[str] = []
        self._thoughts: list[str] = []
        self.usage: Usage = Usage()
        self._usage_accumulator = UsageAccumulator()
        self._stream_lock = Lock()
        self._cancel_event = Event()
        self._client_gone = self._content_barrier = self._marked = False
        self._bridge = (
            build_agy_live_bridge(
                emulate_tools=True,
                sse_writer=self._forward,
                tool_schemas=ctx.tool_schemas,
                tool_choice=getattr(ctx, "tool_choice", None),
                turn_policy=self.turn_policy,
                req_id=self.req_id,
            )
            if ctx.emulate_tools
            else None
        )

    def attach_runner(self, runner: AgyReasoningRunner) -> None:
        """Bind late on a cold spawn. A closed lane stops the runner at once."""
        self._runner = runner
        if self._content_barrier or self._cancel_event.is_set():
            _ = runner.stop_and_drain(allow_final_drain=False)

    def delta(self, kind: str, value: str) -> None:
        """Keep and forward a non-empty text delta from stdout."""
        if not value:
            return
        if kind == "content":
            self.drain_before_content()
        elif self._options.sqlite_lane:
            self._notify(kind)  # Still upstream activity, never output.
            return
        (self._texts if kind == "content" else self._thoughts).append(value)
        self._notify(kind)
        try:
            with self._stream_lock:
                self._route(kind, value)
        finally:
            if self._client_gone:
                self.cancel_hard()

    def tool_calls(self, calls: Sequence[object]) -> None:
        """Never written to SSE: the server would send them as reasoning_content."""
        if calls:
            self.drain_before_content()
            self._notify("tool_calls")
            if self._bridge is not None:
                self._bridge.on_delta_tool_calls(
                    cast("Sequence[Mapping[str, object]]", calls)
                )

    def observe_usage(self, update: UsageUpdate | None) -> None:
        """Take the last valid snapshot, a cumulative session counter is rejected."""
        turn_usage = self._usage_accumulator.observe(update)
        if turn_usage is not None:
            self.usage = turn_usage_to_legacy(turn_usage)

    def handle_runner_effects(self, effects: tuple[FsmEffect, ...]) -> None:
        """Deliver SQLite effects. The runner calls this outside its own locks."""
        if not self._options.sqlite_lane:
            return
        with self._stream_lock:
            veto, deadline = self._apply(effects)
        extend = self._options.extend_deadline
        if veto:
            self.cancel_hard(veto)
        elif deadline is not None and extend and not self._cancel_event.is_set():
            extend(deadline)

    def cancel_hard(self, reason: str = CLIENT_DISCONNECTED_CODE) -> None:
        """Stop SQLite delivery from any thread. Must not take _stream_lock."""
        if reason == CLIENT_DISCONNECTED_CODE:
            self._client_gone = True
        self._cancel_event.set()
        if self._runner is not None:
            self._runner.cancel(reason)

    def drain_before_content(self) -> None:
        """Flush SQLite reasoning once, then refuse all later reasoning."""
        if not self._content_barrier:
            self._close_reasoning_lane()
        if self._client_gone:
            self.cancel_hard()
            raise_client_disconnected("client_disconnected: before content")

    def runner_joined(self) -> bool:
        """True when no runner thread or CID lease is left behind."""
        return self._runner is None or self._runner.metrics().joined

    def finish(self) -> TurnResult:
        """End the attempt: drain the runner, then build the result."""
        return self.result()

    def result(self) -> TurnResult:
        """Build a result whose events match what was already streamed."""
        self.drain_before_content()
        if self._bridge is not None:
            # No raw_text: a fallback would return the suppressed call markup.
            final_result = self._bridge.finalize()
            return make_turn_result(
                final_result.text,
                final_result.reasoning,
                self._usage_accumulator.current,
                tool_calls=final_result.tool_calls,
                events=final_result.events,
            )
        text, reasoning = "".join(self._texts), "".join(self._thoughts)
        events: list[TurnEvent] = []
        if reasoning:
            events.append(TurnEvent("reasoning", reasoning))
        if text:
            events.append(TurnEvent("content", text))
        return make_turn_result(
            text, reasoning, self._usage_accumulator.current, events=tuple(events)
        )

    def _close_reasoning_lane(self) -> None:
        runner, exited = self._runner, True
        if runner is not None:
            if self._probe_client_gone():
                self.cancel_hard()
            drain = not self._cancel_event.is_set()
            exited = runner.stop_and_drain(allow_final_drain=drain)
        with self._stream_lock:
            self._content_barrier = True
        if runner is not None and not exited:
            # A slow write held the runner. It is over now, so free the CID lease.
            _ = runner.stop_and_drain(allow_final_drain=False)

    def _apply(self, effects: tuple[FsmEffect, ...]) -> tuple[str, float | None]:
        """Return the reason to cancel and the deadline earned by accepted text."""
        accepted, deadline = False, None
        for effect in effects:
            if isinstance(effect, ExtendSlidingWindow):
                deadline = effect.new_deadline_s
            elif isinstance(effect, EmitReasoningDelta) and effect.text:
                if self._content_barrier or self._cancel_event.is_set():
                    return "", None
                if veto := self._veto():
                    return veto, None
                if not self._write_reasoning(effect.text):
                    return CLIENT_DISCONNECTED_CODE, None
                accepted = True
        return "", deadline if accepted else None

    def _veto(self) -> str:
        if self._probe_client_gone():
            return CLIENT_DISCONNECTED_CODE
        policy = self._options.policy_eval
        if policy is not None and not policy().enabled:
            return "flag_disabled_pre_sse"
        return ""

    def _probe_client_gone(self) -> bool:
        probe = self._ctx.client_gone
        if probe is not None and probe():
            self._client_gone = True
        return self._client_gone

    def _write_reasoning(self, text: str) -> bool:
        self._notify("reasoning_content")
        try:
            self._route("reasoning_content", text)
        except BackendProtocolError:
            if not self._client_gone:
                raise
            return False
        self._thoughts.append(text)
        return True

    def _route(self, kind: str, value: str) -> None:
        if self._bridge is None:
            _ = self._forward(kind, value)
        else:
            lane = "content" if kind == "content" else "reasoning"
            _ = self._bridge.on_sse_event(lane, value)

    def _forward(self, kind: str, value: str) -> bool:
        """The only exit to the client. A refusal aborts the turn."""
        if self._client_gone:
            raise BackendProtocolError(CLIENT_DISCONNECTED_CODE)
        if self._writer is None:
            return True
        lane = "reasoning_content" if kind == "reasoning" else kind
        if lane != "content" and self._options.sqlite_lane:
            self._mark_once()  # Before the write: it cannot be taken back.
        try:
            accepted = self._writer(lane, value)
        except (ConnectionError, ResidentStreamError) as exc:
            # A leaked BrokenPipeError would make AgyTurnResume replay the turn.
            resident = isinstance(exc, ResidentStreamError)
            if resident and not is_client_disconnected_error(exc):
                raise
            accepted = False
        if accepted is False:
            self._client_gone = True
            raise BackendProtocolError(CLIENT_DISCONNECTED_CODE)
        return True

    def _mark_once(self) -> None:
        mark = self._options.mark_emitted
        if not self._marked and mark is not None:
            self._marked = True
            mark()

    def _notify(self, kind: str) -> None:
        if self._ctx.on_activity is not None:
            self._ctx.on_activity(kind)
