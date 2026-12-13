'''Pure, zero-I/O stream termination finite-state machine.'''

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class StreamPhase(str, Enum):
    OPEN = 'open'
    RECOVERY_PENDING = 'recovery_pending'
    TERMINAL = 'terminal'


class StreamOutcomeKind(str, Enum):
    DONE = 'done'
    ERROR = 'error'
    ABORTED = 'aborted'
    CLIENT_DISCONNECTED = 'client_disconnected'


@dataclass(frozen=True)
class TerminationPolicyConfig:
    enabled: bool = False
    stdout_idle_timeout_s: float = 120.0
    sqlite_progress_grace_s: float = 60.0


@dataclass(frozen=True)
class StreamFsmState:
    phase: StreamPhase
    epoch: int
    http200_committed: bool
    has_partial_output: bool
    terminal_emitted: bool
    outcome: StreamOutcomeKind | None = None
    reason: str = ''


@dataclass(frozen=True)
class StreamEvent:
    kind: str
    epoch: int
    rc: int | None = None
    reason: str = ''
    explicit_recovery_ok: bool = False


@dataclass(frozen=True)
class TerminationStepResult:
    next_state: StreamFsmState
    emit_error_frame: bool
    emit_done_frame: bool
    error_payload_code: str
    ignored_stale_epoch: bool


def _no_op(
    state: StreamFsmState, ignored_stale_epoch: bool = False
) -> TerminationStepResult:
    return TerminationStepResult(
        state, False, False, '', ignored_stale_epoch
    )


def _state_result(state: StreamFsmState) -> TerminationStepResult:
    return TerminationStepResult(state, False, False, '', False)


def _terminal_result(
    state: StreamFsmState,
    outcome: StreamOutcomeKind,
    reason: str,
    error_code: str,
    close_committed: bool = True,
) -> TerminationStepResult:
    committed = close_committed and state.http200_committed
    emit_error = committed and outcome is StreamOutcomeKind.ERROR
    emit_done = committed and outcome in (
        StreamOutcomeKind.DONE,
        StreamOutcomeKind.ERROR,
    )
    next_state = replace(
        state,
        phase=StreamPhase.TERMINAL,
        terminal_emitted=state.terminal_emitted or emit_error or emit_done,
        outcome=outcome,
        reason=reason,
    )
    return TerminationStepResult(
        next_state,
        emit_error,
        emit_done,
        error_code if emit_error else '',
        False,
    )


def _process_exit(
    state: StreamFsmState, event: StreamEvent
) -> TerminationStepResult:
    succeeded = event.rc == 0 or event.explicit_recovery_ok
    if succeeded:
        return _terminal_result(state, StreamOutcomeKind.DONE, event.reason, '')
    return _terminal_result(
        state,
        StreamOutcomeKind.ERROR,
        event.reason or 'process_exit',
        'process_exit',
    )


def _step_close(
    state: StreamFsmState, event: StreamEvent
) -> TerminationStepResult:
    accepted = replace(state, epoch=event.epoch)
    if event.kind == 'timeout':
        return _terminal_result(
            accepted,
            StreamOutcomeKind.ERROR,
            event.reason or 'idle_timeout',
            'idle_timeout',
        )
    if event.kind == 'client_disconnect':
        return _terminal_result(
            accepted,
            StreamOutcomeKind.CLIENT_DISCONNECTED,
            event.reason or 'client_disconnected',
            '',
            False,
        )
    return _no_op(state)


def _step_enabled(
    state: StreamFsmState, event: StreamEvent
) -> TerminationStepResult:
    if event.kind == 'http200_commit':
        next_state = replace(
            state,
            phase=StreamPhase.OPEN,
            epoch=event.epoch,
            http200_committed=True,
        )
        return _state_result(next_state)
    if event.kind == 'chunk':
        next_state = replace(
            state,
            epoch=event.epoch,
            has_partial_output=True,
        )
        return _state_result(next_state)
    if event.kind == 'recovery_confirmed':
        if state.phase is not StreamPhase.RECOVERY_PENDING:
            return _no_op(state)
        next_state = replace(
            state,
            phase=StreamPhase.OPEN,
            epoch=event.epoch,
            reason='',
        )
        return _state_result(next_state)
    return _step_close(state, event)


def step_stream_termination(
    state: StreamFsmState,
    event: StreamEvent,
    config: TerminationPolicyConfig,
) -> TerminationStepResult:
    '''Apply one event while enforcing epoch and terminal fencing.'''
    if event.epoch < state.epoch:
        return _no_op(state, True)
    if state.phase is StreamPhase.TERMINAL:
        return _no_op(state)
    if event.kind == 'process_exit':
        accepted = replace(state, epoch=event.epoch)
        return _process_exit(accepted, event)
    if not config.enabled:
        return _no_op(state)
    return _step_enabled(state, event)


def is_stream_alive(
    now: float,
    last_stdout_at: float,
    last_sqlite_progress_at: float | None,
    config: TerminationPolicyConfig,
) -> tuple[bool, str]:
    '''Use stdout or SQLite reasoning progress as a composite heartbeat.'''
    stdout_active = now - last_stdout_at < config.stdout_idle_timeout_s
    if stdout_active:
        return True, 'stdout_active'
    sqlite_active = (
        last_sqlite_progress_at is not None
        and now - last_sqlite_progress_at < config.sqlite_progress_grace_s
    )
    if sqlite_active:
        return True, 'sqlite_progress_active'
    return False, 'idle_timeout'
