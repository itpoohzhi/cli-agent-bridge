'''L1 tests for the pure stream termination FSM.'''

from __future__ import annotations

import pytest

from core.stream_termination_fsm import (
    StreamEvent,
    StreamFsmState,
    StreamOutcomeKind,
    StreamPhase,
    TerminationPolicyConfig,
    is_stream_alive,
    step_stream_termination,
)


@pytest.mark.parametrize('rc', (0, 1, 3, -9))
@pytest.mark.parametrize('has_partial_output', (False, True))
@pytest.mark.parametrize('http200_committed', (False, True))
def test_process_exit_matrix(
    rc: int,
    has_partial_output: bool,
    http200_committed: bool,
) -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(
        StreamPhase.OPEN,
        3,
        http200_committed,
        has_partial_output,
        False,
    )

    result = step_stream_termination(
        state, StreamEvent('process_exit', 3, rc=rc), config
    )

    assert result.next_state.phase is StreamPhase.TERMINAL
    assert result.emit_done_frame is http200_committed
    if rc == 0:
        assert result.next_state.outcome is StreamOutcomeKind.DONE
        assert not result.emit_error_frame
    else:
        assert result.next_state.outcome is StreamOutcomeKind.ERROR
        assert result.next_state.outcome is not StreamOutcomeKind.DONE
        assert result.emit_error_frame is http200_committed
    if http200_committed:
        assert result.emit_done_frame
        assert result.next_state.terminal_emitted


def test_stale_epoch_is_fenced() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(StreamPhase.OPEN, 5, True, False, False)

    result = step_stream_termination(
        state, StreamEvent('process_exit', 4, rc=0), config
    )

    assert result.next_state == state
    assert result.ignored_stale_epoch
    assert not result.emit_error_frame
    assert not result.emit_done_frame


def test_terminal_state_is_idempotent() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(StreamPhase.OPEN, 0, True, False, False)
    first = step_stream_termination(
        state, StreamEvent('process_exit', 0, rc=0), config
    )

    second = step_stream_termination(
        first.next_state, StreamEvent('process_exit', 0, rc=0), config
    )

    assert first.emit_done_frame
    assert second.next_state == first.next_state
    assert not second.ignored_stale_epoch
    assert not second.emit_error_frame
    assert not second.emit_done_frame


def test_explicit_recovery_allows_nonzero_exit_to_finish_done() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(StreamPhase.OPEN, 0, True, True, False)
    event = StreamEvent(
        'process_exit', 0, rc=3, explicit_recovery_ok=True
    )

    result = step_stream_termination(state, event, config)

    assert result.next_state.outcome is StreamOutcomeKind.DONE
    assert result.emit_done_frame
    assert not result.emit_error_frame


def test_recovery_confirmation_leaves_pending_phase() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(
        StreamPhase.RECOVERY_PENDING, 2, True, True, False
    )

    result = step_stream_termination(
        state, StreamEvent('recovery_confirmed', 2), config
    )

    assert result.next_state.phase is StreamPhase.OPEN
    assert result.next_state.epoch == 2
    assert not result.emit_done_frame


@pytest.mark.parametrize(
    ('last_stdout_at', 'last_sqlite_progress_at', 'expected_alive'),
    (
        (890.0, None, True),
        (800.0, 950.0, True),
        (800.0, 900.0, False),
        (800.0, None, False),
    ),
)
def test_composite_liveness_watchdog(
    last_stdout_at: float,
    last_sqlite_progress_at: float | None,
    expected_alive: bool,
) -> None:
    config = TerminationPolicyConfig(
        enabled=True,
        stdout_idle_timeout_s=120.0,
        sqlite_progress_grace_s=60.0,
    )

    alive, reason = is_stream_alive(
        1000.0, last_stdout_at, last_sqlite_progress_at, config
    )

    assert alive is expected_alive
    if not expected_alive:
        assert reason == 'idle_timeout'


def test_liveness_timeout_boundaries_are_stale() -> None:
    config = TerminationPolicyConfig(
        enabled=True,
        stdout_idle_timeout_s=120.0,
        sqlite_progress_grace_s=60.0,
    )

    assert not is_stream_alive(1000.0, 880.0, None, config)[0]
    assert not is_stream_alive(1000.0, 800.0, 940.0, config)[0]


def test_timeout_closes_committed_stream_with_error_and_done() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(StreamPhase.OPEN, 0, True, True, False)

    result = step_stream_termination(
        state, StreamEvent('timeout', 0), config
    )

    assert result.next_state.outcome is StreamOutcomeKind.ERROR
    assert result.emit_error_frame
    assert result.emit_done_frame
    assert result.error_payload_code == 'idle_timeout'


def test_client_disconnect_is_terminal_without_frames() -> None:
    config = TerminationPolicyConfig(enabled=True)
    state = StreamFsmState(StreamPhase.OPEN, 0, True, False, False)

    result = step_stream_termination(
        state, StreamEvent('client_disconnect', 0), config
    )

    assert result.next_state.phase is StreamPhase.TERMINAL
    assert result.next_state.outcome is StreamOutcomeKind.CLIENT_DISCONNECTED
    assert not result.emit_error_frame
    assert not result.emit_done_frame


def test_disabled_policy_ignores_optional_timeout_transition() -> None:
    state = StreamFsmState(StreamPhase.OPEN, 0, True, False, False)

    result = step_stream_termination(
        state, StreamEvent('timeout', 0), TerminationPolicyConfig()
    )

    assert result.next_state == state
    assert not result.emit_error_frame
    assert not result.emit_done_frame
