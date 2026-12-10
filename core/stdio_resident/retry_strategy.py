"""Zero-I/O fail-fast policy for Codex `willRetry` reconnect events.

Pure functions over frozen snapshots; no I/O, no adapters, no server imports.
An optional trace sink may be injected but is never invoked unless provided.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

_POLICY_REV = "baseline"


@dataclass(frozen=True)
class RetryPolicySnapshot:
    """Immutable policy bounds for a reconnect window."""

    enabled: bool
    max_will_retry_count: int
    policy_revision: str = _POLICY_REV
    standard_profile_parity: bool = True


@dataclass(frozen=True)
class ReconnectState:
    """Observed reconnect bookkeeping for one bound thread/turn epoch."""

    seen: int = 0
    terminal: bool = False
    thread_id: str | None = None
    turn_id: str | None = None
    epoch: int = 0
    policy_revision: str = _POLICY_REV


@dataclass(frozen=True)
class RetryTraceEvent:
    """Structured emit for an injected trace sink (never written by this module)."""

    thread_id: str | None
    turn_id: str | None
    epoch: int
    seen: int
    action: str
    policy_revision: str
    monotonic_ms: int


@dataclass(frozen=True)
class RetryDecision:
    """Result of applying one event: new state plus fail verdict."""

    state: ReconnectState
    should_fail: bool
    reason: str | None = None
    trace: RetryTraceEvent | None = None


def _emit(
    sink: Callable[[RetryTraceEvent], None] | None,
    event: RetryTraceEvent,
) -> None:
    """Invoke the injected sink only when the caller supplied one."""
    if sink is not None:
        sink(event)


def _is_fenced(state: ReconnectState, *, thread_id: str | None, turn_id: str | None, epoch: int) -> bool:
    """True when the event does not belong to the bound epoch/thread/turn.

    An unbound ``thread_id``/``turn_id`` accepts the first event that binds it;
    once bound, mismatched identifiers fence the event out without mutating
    ``seen``.
    """
    if epoch != state.epoch:
        return True
    if state.thread_id is not None and thread_id != state.thread_id:
        return True
    if state.turn_id is not None and turn_id != state.turn_id:
        return True
    return False


def _base_trace(
    state: ReconnectState,
    *,
    thread_id: str | None,
    turn_id: str | None,
    epoch: int,
    action: str,
    monotonic_ms: int,
) -> RetryTraceEvent:
    """Build a trace reflecting the pre-event observed count."""
    return RetryTraceEvent(
        thread_id=thread_id,
        turn_id=turn_id,
        epoch=epoch,
        seen=state.seen,
        action=action,
        policy_revision=state.policy_revision,
        monotonic_ms=monotonic_ms,
    )


def on_will_retry(
    state: ReconnectState,
    policy: RetryPolicySnapshot,
    *,
    thread_id: str | None,
    turn_id: str | None,
    epoch: int,
    monotonic_ms: int = 0,
    sink: Callable[[RetryTraceEvent], None] | None = None,
) -> RetryDecision:
    """Consume one `willRetry` event; fail fast once `seen` exceeds K.

    Terminal states are answered idempotently; foreign epochs/threads/turns
    are fenced out without mutating `seen`. Saturation caps `seen` at K+1.
    """
    if state.terminal:
        trace = _base_trace(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="will_retry_terminal", monotonic_ms=monotonic_ms)
        _emit(sink, trace)
        return RetryDecision(state=state, should_fail=False, reason="already_terminal", trace=trace)
    if _is_fenced(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch):
        trace = _base_trace(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="will_retry_fenced", monotonic_ms=monotonic_ms)
        _emit(sink, trace)
        return RetryDecision(state=state, should_fail=False, reason="fenced", trace=trace)
    limit = policy.max_will_retry_count
    seen = min(state.seen + 1, limit + 1)
    bound = replace(
        state,
        seen=seen,
        thread_id=thread_id if state.thread_id is None else state.thread_id,
        turn_id=turn_id if state.turn_id is None else state.turn_id,
        policy_revision=policy.policy_revision,
    )
    if limit > 0 and seen > limit:
        terminal_state = replace(bound, terminal=True)
        trace = _base_trace(terminal_state, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="will_retry_limit_exceeded", monotonic_ms=monotonic_ms)
        _emit(sink, trace)
        return RetryDecision(state=terminal_state, should_fail=True, reason="will_retry_limit_exceeded", trace=trace)
    trace = _base_trace(bound, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="will_retry", monotonic_ms=monotonic_ms)
    _emit(sink, trace)
    return RetryDecision(state=bound, should_fail=False, trace=trace)


def on_useful_progress(
    state: ReconnectState,
    *,
    thread_id: str | None,
    turn_id: str | None,
    epoch: int,
    monotonic_ms: int = 0,
    sink: Callable[[RetryTraceEvent], None] | None = None,
) -> RetryDecision:
    """Record useful progress: reset `seen` to 0, unblocking retries up to K."""
    if state.terminal:
        trace = _base_trace(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="useful_progress_terminal", monotonic_ms=monotonic_ms)
        _emit(sink, trace)
        return RetryDecision(state=state, should_fail=False, reason="already_terminal", trace=trace)
    if _is_fenced(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch):
        trace = _base_trace(state, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="useful_progress_fenced", monotonic_ms=monotonic_ms)
        _emit(sink, trace)
        return RetryDecision(state=state, should_fail=False, reason="fenced", trace=trace)
    recovered = replace(
        state,
        seen=0,
        thread_id=thread_id if state.thread_id is None else state.thread_id,
        turn_id=turn_id if state.turn_id is None else state.turn_id,
    )
    trace = _base_trace(recovered, thread_id=thread_id, turn_id=turn_id, epoch=epoch, action="useful_progress", monotonic_ms=monotonic_ms)
    _emit(sink, trace)
    return RetryDecision(state=recovered, should_fail=False, trace=trace)
