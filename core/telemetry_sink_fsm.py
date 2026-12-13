"""Layer 1 чистый zero-I/O конечный автомат приёмника телеметрии с epoch-fencing и quiesce-барьером."""

from __future__ import annotations

from dataclasses import dataclass
from typing import final

from core.telemetry_contracts import SinkName, SinkState

__all__ = (
    "BASE_BACKOFF_SECONDS",
    "MAX_BACKOFF_SECONDS",
    "SinkFsmDecision",
    "SinkFsmEvent",
    "SinkFsmSnapshot",
    "transition",
)

BASE_BACKOFF_SECONDS: float = 0.5
MAX_BACKOFF_SECONDS: float = 30.0
_LIVE_STATES: frozenset[SinkState] = frozenset(
    {SinkState.ACTIVE, SinkState.RETRY_BACKOFF, SinkState.DEGRADED_OVERFLOW}
)


@final
@dataclass(frozen=True, slots=True)
class SinkFsmSnapshot:
    """Неизменяемое состояние конечного автомата приёмника телеметрии."""

    sink: SinkName
    state: SinkState
    epoch: int
    consecutive_errors: int = 0
    next_retry_epoch: float = 0.0


@final
@dataclass(frozen=True, slots=True)
class SinkFsmEvent:
    """Входное событие для чистого перехода FSM приёмника."""

    kind: str
    epoch: int
    now_epoch: float
    overflow_detected: bool = False


@final
@dataclass(frozen=True, slots=True)
class SinkFsmDecision:
    """Результат чистого перехода FSM приёмника."""

    next_snapshot: SinkFsmSnapshot
    accepted: bool
    record_gap: bool = False
    drop_after_quiesce: bool = False


def _compute_backoff(consecutive_errors: int) -> float:
    exponent = max(0, min(consecutive_errors - 1, 16))
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * float(1 << exponent))


def _reject(snap: SinkFsmSnapshot, *, drop_after_quiesce: bool = False) -> SinkFsmDecision:
    return SinkFsmDecision(
        next_snapshot=snap,
        accepted=False,
        record_gap=False,
        drop_after_quiesce=drop_after_quiesce,
    )


def _with_state(
    snap: SinkFsmSnapshot,
    state: SinkState,
    epoch: int,
    *,
    errors: int = 0,
    retry_epoch: float = 0.0,
) -> SinkFsmSnapshot:
    return SinkFsmSnapshot(
        sink=snap.sink,
        state=state,
        epoch=epoch,
        consecutive_errors=errors,
        next_retry_epoch=retry_epoch,
    )


def _on_backoff_error(
    snap: SinkFsmSnapshot,
    ev: SinkFsmEvent,
    *,
    target_state: SinkState,
    record_gap: bool,
) -> SinkFsmDecision:
    next_errors = snap.consecutive_errors + 1
    next_retry = ev.now_epoch + _compute_backoff(next_errors)
    next_snap = _with_state(snap, target_state, ev.epoch, errors=next_errors, retry_epoch=next_retry)
    return SinkFsmDecision(next_snapshot=next_snap, accepted=True, record_gap=record_gap)


def _transition_write(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    if ev.overflow_detected:
        return _on_backoff_error(snap, ev, target_state=SinkState.DEGRADED_OVERFLOW, record_gap=True)
    if snap.state is SinkState.ACTIVE:
        next_snap = _with_state(
            snap,
            SinkState.ACTIVE,
            ev.epoch,
            errors=snap.consecutive_errors,
            retry_epoch=snap.next_retry_epoch,
        )
        return SinkFsmDecision(next_snapshot=next_snap, accepted=True)
    if not (ev.now_epoch >= snap.next_retry_epoch):
        return _reject(snap)
    next_snap = _with_state(
        snap,
        SinkState.ACTIVE,
        ev.epoch,
        errors=snap.consecutive_errors,
        retry_epoch=snap.next_retry_epoch,
    )
    return SinkFsmDecision(next_snapshot=next_snap, accepted=True)


def _transition_live(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    if ev.kind == "quiesce":
        next_snap = _with_state(
            snap,
            SinkState.QUIESCING,
            ev.epoch,
            errors=snap.consecutive_errors,
            retry_epoch=snap.next_retry_epoch,
        )
        return SinkFsmDecision(next_snapshot=next_snap, accepted=True)
    if ev.kind == "disable":
        return SinkFsmDecision(next_snapshot=_with_state(snap, SinkState.DISABLED, ev.epoch), accepted=True)
    if ev.kind == "success":
        return SinkFsmDecision(next_snapshot=_with_state(snap, SinkState.ACTIVE, ev.epoch), accepted=True)
    if ev.kind == "error":
        target = (
            SinkState.DEGRADED_OVERFLOW
            if (ev.overflow_detected or snap.state is SinkState.DEGRADED_OVERFLOW)
            else SinkState.RETRY_BACKOFF
        )
        return _on_backoff_error(snap, ev, target_state=target, record_gap=ev.overflow_detected)
    if ev.kind == "write":
        return _transition_write(snap, ev)
    return _reject(snap)


def transition(snap: SinkFsmSnapshot, ev: SinkFsmEvent) -> SinkFsmDecision:
    """Чистый детерминированный переход FSM приёмника с epoch-fencing и quiesce-барьером."""
    if ev.epoch < snap.epoch:
        return _reject(snap)
    if snap.state is SinkState.QUIESCED:
        return _reject(snap, drop_after_quiesce=(ev.kind == "write"))
    if snap.state is SinkState.QUIESCING:
        if ev.kind == "quiesced":
            return SinkFsmDecision(next_snapshot=_with_state(snap, SinkState.QUIESCED, ev.epoch), accepted=True)
        return _reject(snap)
    if snap.state is SinkState.DISABLED:
        if ev.kind == "enable":
            return SinkFsmDecision(next_snapshot=_with_state(snap, SinkState.ACTIVE, ev.epoch), accepted=True)
        return _reject(snap)
    if snap.state in _LIVE_STATES:
        return _transition_live(snap, ev)
    return _reject(snap)
