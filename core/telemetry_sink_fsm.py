"""Pure sink FSM and prefix filtering; runtime timer values use monotonic seconds."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import final

from core.telemetry_contracts import EventRecordLike, SinkAckCursor, SinkName, SinkState

BASE_BACKOFF_SECONDS: float = 0.5
MAX_BACKOFF_SECONDS: float = 30.0
_LIVE_STATES = frozenset({SinkState.ACTIVE, SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW})


@final
@dataclass(frozen=True, slots=True)
class SinkFsmSnapshot:
    """Immutable state; next_retry_epoch is a runtime monotonic deadline."""

    sink: SinkName
    state: SinkState
    epoch: int
    consecutive_errors: int = 0
    next_retry_epoch: float = 0.0


@final
@dataclass(frozen=True, slots=True)
class SinkFsmEvent:
    """Input; now_epoch retains its historical name but uses the caller's monotonic clock."""

    kind: str
    epoch: int
    now_epoch: float
    overflow_detected: bool = False


@final
@dataclass(frozen=True, slots=True)
class SinkFsmDecision:
    next_snapshot: SinkFsmSnapshot
    accepted: bool
    record_gap: bool = False
    drop_after_quiesce: bool = False


def _compute_backoff(consecutive_errors: int) -> float:
    exponent = max(0, min(consecutive_errors - 1, 16))
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * float(1 << exponent))


def _reject(snap: SinkFsmSnapshot, *, drop_after_quiesce: bool = False) -> SinkFsmDecision:
    return SinkFsmDecision(snap, False, drop_after_quiesce=drop_after_quiesce)


def _with_state(
    snap: SinkFsmSnapshot, state: SinkState, epoch: int, *, errors: int = 0, retry_epoch: float = 0.0,
) -> SinkFsmSnapshot:
    return SinkFsmSnapshot(snap.sink, state, epoch, errors, retry_epoch)


def _on_backoff_error(
    snap: SinkFsmSnapshot, ev: SinkFsmEvent, *, target_state: SinkState, record_gap: bool,
) -> SinkFsmDecision:
    errors = snap.consecutive_errors + 1
    updated = _with_state(snap, target_state, ev.epoch, errors=errors,
                          retry_epoch=ev.now_epoch + _compute_backoff(errors))
    return SinkFsmDecision(updated, True, record_gap)


def _transition_write(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    if ev.overflow_detected:
        return _on_backoff_error(snap, ev, target_state=SinkState.DEGRADED_OVERFLOW, record_gap=True)
    if snap.state is not SinkState.ACTIVE and ev.now_epoch < snap.next_retry_epoch:
        return _reject(snap)
    return SinkFsmDecision(replace(snap, state=SinkState.ACTIVE, epoch=ev.epoch), True)


def _transition_live(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    if ev.kind == "quiesce":
        return SinkFsmDecision(replace(snap, state=SinkState.QUIESCING, epoch=ev.epoch), True)
    if ev.kind == "disable":
        return SinkFsmDecision(_with_state(snap, SinkState.DISABLED, ev.epoch), True)
    if ev.kind == "success":
        return SinkFsmDecision(_with_state(snap, SinkState.ACTIVE, ev.epoch), True)
    if ev.kind == "error":
        target = (SinkState.DEGRADED_OVERFLOW
                  if ev.overflow_detected or snap.state is SinkState.DEGRADED_OVERFLOW else SinkState.RETRY_BACKOFF)
        return _on_backoff_error(snap, ev, target_state=target, record_gap=ev.overflow_detected)
    if ev.kind == "write":
        return _transition_write(snap, ev)
    return _reject(snap)


def transition(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    """Deterministic epoch fencing, with completion allowed during the quiesce barrier."""
    if ev.epoch < snap.epoch:
        return _reject(snap)
    if snap.state is SinkState.QUIESCED:
        return _reject(snap, drop_after_quiesce=ev.kind == "write")
    if snap.state is SinkState.QUIESCING:
        if ev.kind == "quiesced":
            return SinkFsmDecision(replace(snap, state=SinkState.QUIESCED, epoch=ev.epoch), True)
        if ev.kind == "error":
            return _on_backoff_error(snap, ev, target_state=SinkState.QUIESCING, record_gap=ev.overflow_detected)
        if ev.kind == "success":
            return SinkFsmDecision(_with_state(snap, SinkState.QUIESCING, ev.epoch), True)
        return _reject(snap)
    if snap.state is SinkState.DISABLED:
        if ev.kind == "quiesce":
            return SinkFsmDecision(replace(snap, state=SinkState.QUIESCING, epoch=ev.epoch), True)
        if ev.kind == "enable":
            return SinkFsmDecision(_with_state(snap, SinkState.ACTIVE, ev.epoch), True)
        return _reject(snap)
    return _transition_live(snap, ev) if snap.state in _LIVE_STATES else _reject(snap)


def initial_fsm(
    previous: SinkFsmSnapshot, cursor: SinkAckCursor | None, enabled: bool, epoch: int, now: float,
) -> SinkFsmSnapshot:
    """Never reuse a persisted monotonic deadline across process restarts."""
    if not enabled:
        return SinkFsmSnapshot(previous.sink, SinkState.DISABLED, epoch)
    if cursor and cursor.state in (SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW):
        return SinkFsmSnapshot(previous.sink, cursor.state, epoch, cursor.error_count,
                               now + _compute_backoff(cursor.error_count))
    if previous.state in (SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW):
        return replace(previous, epoch=epoch)
    return SinkFsmSnapshot(previous.sink, SinkState.ACTIVE, epoch)


def event_key(event: EventRecordLike) -> str:
    return next((value for name in ("event_id", "_spool_id", "request_id")
                 if isinstance(value := event.get(name), str) and value), "")


def pending_events(
    events: Sequence[EventRecordLike], ends: Sequence[int], cursor: SinkAckCursor | None, tail: frozenset[str],
) -> list[EventRecordLike]:
    """Filter each event against its own end offset, plus recovered/written identities."""
    seen, pending = set(tail), []
    for event, end in zip(events, ends, strict=True):
        if cursor and end <= cursor.offset:
            continue
        key = event_key(event)
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        pending.append(event)
    return pending
