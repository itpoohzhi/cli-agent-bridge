"""Чистая таблица переходов FSM server-loop с fencing по (lease_id, epoch)."""

# pyright: strict

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class ExecLoopState(StrEnum):
    """Состояния жизненного цикла одного server-loop turn."""

    ADMITTED = "ADMITTED"
    POSSIBLE_EFFECT = "POSSIBLE_EFFECT"
    COMPLETED = "COMPLETED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class ExecLoopEvent(StrEnum):
    """События FSM, включая явные отказы стрима и инвалидацию слота (GRAFT-05)."""

    START_EFFECT = "start_effect"
    COMPLETE = "complete"
    CANCEL_BEFORE_EFFECT = "cancel_before_effect"
    CANCEL_AFTER_EFFECT = "cancel_after_effect"
    HTTP_502 = "http_502"
    HTTP_504 = "http_504"
    EOF = "eof"
    SSE_OVERFLOW = "sse_overflow"
    LIVE_INVALIDATED = "live_invalidated"
    REVOKE = "revoke"


_TERMINAL_STATES: Final[frozenset[ExecLoopState]] = frozenset(
    {ExecLoopState.COMPLETED, ExecLoopState.UNKNOWN, ExecLoopState.CANCELLED}
)

_UNKNOWN_EVENTS: Final[frozenset[ExecLoopEvent]] = frozenset(
    {
        ExecLoopEvent.CANCEL_AFTER_EFFECT,
        ExecLoopEvent.HTTP_502,
        ExecLoopEvent.HTTP_504,
        ExecLoopEvent.EOF,
        ExecLoopEvent.SSE_OVERFLOW,
        ExecLoopEvent.LIVE_INVALIDATED,
        ExecLoopEvent.REVOKE,
    }
)

_TRANSITIONS: Final[dict[tuple[ExecLoopState, ExecLoopEvent], ExecLoopState]] = {
    (ExecLoopState.ADMITTED, ExecLoopEvent.START_EFFECT): ExecLoopState.POSSIBLE_EFFECT,
    (ExecLoopState.ADMITTED, ExecLoopEvent.COMPLETE): ExecLoopState.COMPLETED,
    (ExecLoopState.ADMITTED, ExecLoopEvent.CANCEL_BEFORE_EFFECT): ExecLoopState.CANCELLED,
    (ExecLoopState.ADMITTED, ExecLoopEvent.REVOKE): ExecLoopState.CANCELLED,
    (ExecLoopState.ADMITTED, ExecLoopEvent.HTTP_502): ExecLoopState.UNKNOWN,
    (ExecLoopState.ADMITTED, ExecLoopEvent.HTTP_504): ExecLoopState.UNKNOWN,
    (ExecLoopState.ADMITTED, ExecLoopEvent.EOF): ExecLoopState.UNKNOWN,
    (ExecLoopState.ADMITTED, ExecLoopEvent.SSE_OVERFLOW): ExecLoopState.UNKNOWN,
    (ExecLoopState.ADMITTED, ExecLoopEvent.LIVE_INVALIDATED): ExecLoopState.UNKNOWN,
    (ExecLoopState.POSSIBLE_EFFECT, ExecLoopEvent.COMPLETE): ExecLoopState.COMPLETED,
    **{
        (ExecLoopState.POSSIBLE_EFFECT, event): ExecLoopState.UNKNOWN
        for event in _UNKNOWN_EVENTS
    },
}


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Результат одного шага FSM без скрытого retry/failover."""

    accepted: bool
    state: ExecLoopState
    epoch: int
    retry_allowed: bool
    failover_allowed: bool
    invalidate_slot: bool
    cleanup_required: bool
    reason: str


class ExecLoopFsm:
    """Идемпотентный автомат состояния попытки с жёсткой изоляцией эпохи."""

    def __init__(self, lease_id: str, epoch: int = 1) -> None:
        if not lease_id or epoch < 1:
            raise ValueError("invalid_fsm_identity")
        self._lease_id: str = lease_id
        self._epoch: int = epoch
        self._state: ExecLoopState = ExecLoopState.ADMITTED

    @property
    def lease_id(self) -> str:
        return self._lease_id

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def state(self) -> ExecLoopState:
        return self._state

    @property
    def is_terminal(self) -> bool:
        return self._state in _TERMINAL_STATES

    def advance(self, lease_id: str, epoch: int, event: ExecLoopEvent) -> TransitionResult:
        """Применяет событие только для текущей пары (lease_id, epoch)."""
        if lease_id != self._lease_id or epoch != self._epoch:
            return TransitionResult(
                accepted=False,
                state=self._state,
                epoch=self._epoch,
                retry_allowed=False,
                failover_allowed=False,
                invalidate_slot=False,
                cleanup_required=False,
                reason="stale_epoch",
            )
        if self._state in _TERMINAL_STATES:
            return TransitionResult(
                accepted=False,
                state=self._state,
                epoch=self._epoch,
                retry_allowed=False,
                failover_allowed=False,
                invalidate_slot=False,
                cleanup_required=False,
                reason="already_terminal",
            )
        next_state = _TRANSITIONS.get((self._state, event))
        if next_state is None:
            return TransitionResult(
                accepted=False,
                state=self._state,
                epoch=self._epoch,
                retry_allowed=False,
                failover_allowed=False,
                invalidate_slot=False,
                cleanup_required=False,
                reason="invalid_transition",
            )
        self._state = next_state
        # После любого сбоя стрима или отмены повтор и failover запрещены (OPEN-04/GRAFT-05).
        invalidate = next_state in (ExecLoopState.UNKNOWN, ExecLoopState.CANCELLED)
        cleanup = invalidate and event in _UNKNOWN_EVENTS | {ExecLoopEvent.CANCEL_BEFORE_EFFECT}
        if invalidate:
            self._epoch += 1
        return TransitionResult(
            accepted=True,
            state=self._state,
            epoch=self._epoch,
            retry_allowed=False,
            failover_allowed=False,
            invalidate_slot=invalidate,
            cleanup_required=cleanup,
            reason=event.value,
        )
