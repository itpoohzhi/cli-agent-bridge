"""L1 unit tests for the zero-I/O fail-fast retry strategy."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from core.stdio_resident.retry_strategy import (
    ReconnectState,
    RetryDecision,
    RetryPolicySnapshot,
    RetryTraceEvent,
    on_useful_progress,
    on_will_retry,
)


def _policy(max_will_retry_count: int) -> RetryPolicySnapshot:
    return RetryPolicySnapshot(enabled=True, max_will_retry_count=max_will_retry_count)


def _retry(state: ReconnectState, policy: RetryPolicySnapshot, seen_events: int, *, sink: Callable[[RetryTraceEvent], None] | None = None) -> tuple[RetryDecision, ReconnectState]:
    decision: RetryDecision | None = None
    for index in range(seen_events):
        decision = on_will_retry(
            state, policy, thread_id="t1", turn_id="u1", epoch=0, monotonic_ms=index, sink=sink
        )
        state = decision.state
    assert decision is not None
    return decision, state


def test_k2_fails_on_third_event_with_seen_k_plus_1():
    policy = _policy(2)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision, state = _retry(state, policy, 2)
    assert decision.should_fail is False
    assert state.seen == 2
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is True
    assert decision.reason == "will_retry_limit_exceeded"
    assert decision.state.seen == 3
    assert decision.state.seen == policy.max_will_retry_count + 1
    assert decision.state.terminal is True


def test_k3_baseline_fails_on_fourth_event():
    policy = _policy(3)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision, state = _retry(state, policy, 3)
    assert decision.should_fail is False
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is True
    assert decision.state.seen == 4


def test_useful_progress_resets_seen_and_rearms_retry_budget():
    policy = _policy(2)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision, state = _retry(state, policy, 1)
    assert state.seen == 1
    decision = on_useful_progress(state, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is False
    assert decision.state.seen == 0
    assert decision.state.terminal is False
    decision, state = _retry(decision.state, policy, 2)
    assert decision.should_fail is False
    assert state.seen == 2
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is True


def test_foreign_epoch_is_fenced_without_mutating_seen():
    policy = _policy(3)
    state = ReconnectState(seen=2, thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=7)
    assert decision.reason == "fenced"
    assert decision.should_fail is False
    assert decision.state is state
    assert state.seen == 2


def test_foreign_thread_id_is_fenced():
    policy = _policy(3)
    state = ReconnectState(seen=2, thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t9", turn_id="u1", epoch=0)
    assert decision.reason == "fenced"
    assert state.seen == 2


def test_foreign_turn_id_is_fenced_when_turn_already_bound():
    policy = _policy(3)
    state = ReconnectState(seen=2, thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u9", epoch=0)
    assert decision.reason == "fenced"
    assert state.seen == 2


def test_unbound_turn_accepts_any_turn_id_first_event():
    policy = _policy(3)
    state = ReconnectState()
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u7", epoch=0)
    assert decision.reason is None
    assert decision.state.turn_id == "u7"
    decision = on_will_retry(decision.state, policy, thread_id="t1", turn_id="u7", epoch=0)
    assert decision.reason is None


def test_terminal_idempotence_no_repeat_fail_and_no_mutation():
    policy = _policy(2)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision, state = _retry(state, policy, 3)
    assert decision.should_fail is True
    assert state.terminal is True
    repeat = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert repeat.should_fail is False
    assert repeat.reason == "already_terminal"
    assert repeat.state.terminal is True
    assert repeat.state.seen == state.seen
    progress = on_useful_progress(state, thread_id="t1", turn_id="u1", epoch=0)
    assert progress.should_fail is False
    assert progress.reason == "already_terminal"
    assert progress.state.terminal is True
    assert progress.state.seen == state.seen


def test_fenced_useful_progress_does_not_reset_seen():
    state = ReconnectState(seen=2, thread_id="t1", turn_id="u1", epoch=0)
    decision = on_useful_progress(state, thread_id="t1", turn_id="u9", epoch=0)
    assert decision.reason == "fenced"
    assert decision.state.seen == 2


def test_trace_sink_receives_retry_trace_event():
    policy = _policy(2)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    events: list[RetryTraceEvent] = []

    def collect(event: RetryTraceEvent) -> None:
        events.append(event)

    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0, sink=collect)
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, RetryTraceEvent)
    assert event.action in {"will_retry", "will_retry_limit_exceeded"}
    assert event.thread_id == "t1"
    assert event.turn_id == "u1"
    assert event.epoch == 0
    assert event.monotonic_ms == 0
    assert event.policy_revision == policy.policy_revision
    assert decision.trace == event


def test_trace_sink_receives_event_on_terminal_and_fenced_paths():
    policy = _policy(1)
    state = ReconnectState(seen=1, terminal=True, thread_id="t1", turn_id="u1", epoch=0)
    events: list[RetryTraceEvent] = []

    def collect(event: RetryTraceEvent) -> None:
        events.append(event)

    on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0, sink=collect)
    on_will_retry(ReconnectState(seen=1, thread_id="t1", turn_id="u1", epoch=0), policy, thread_id="t2", turn_id="u1", epoch=0, sink=collect)
    on_useful_progress(state, thread_id="t1", turn_id="u1", epoch=0, sink=collect)
    assert len(events) == 3
    assert all(isinstance(event, RetryTraceEvent) for event in events)


def test_no_sink_passed_means_no_callable_required():
    policy = _policy(5)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.trace is not None and decision.trace.action == "will_retry"
    assert decision.should_fail is False


def test_k0_never_fails_and_saturates_at_one():
    policy = _policy(0)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is False
    assert decision.state.seen == 1
    decision = on_will_retry(decision.state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is False
    assert decision.state.seen == 1


def test_disabled_policy_still_counts_and_fails_when_limit_exceeded():
    policy = RetryPolicySnapshot(enabled=False, max_will_retry_count=1)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is False
    decision = on_will_retry(decision.state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert decision.should_fail is True
    assert decision.reason == "will_retry_limit_exceeded"


def test_decision_is_frozen_and_reason_defaults_none():
    policy = _policy(3)
    state = ReconnectState(thread_id="t1", turn_id="u1", epoch=0)
    decision = on_will_retry(state, policy, thread_id="t1", turn_id="u1", epoch=0)
    assert isinstance(decision, RetryDecision)
    assert decision.reason is None
    with pytest.raises(Exception):
        setattr(decision, "reason", "x")
