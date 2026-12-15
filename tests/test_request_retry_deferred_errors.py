"""Deferred route-failure recording for the request retry orchestrator."""
from dataclasses import replace

import pytest

from core.request_retry_orchestrator import RequestRetryOrchestrator
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.retry_control import RetrySizing, RetryTokenBucket
from core.route_attempts import RouteRefusal
from core.route_health_policy import RetryBudgetConfig
from core.resilience import RetryPolicy


def flags(**kwargs):
    return replace(
        RequestRetryFlags(retry_replay_gate_fix_enabled=True),
        request_retry_orchestrator_enabled=True,
        request_retry_same_route_enabled=True,
        **kwargs,
    )


def _recording_runtime(monkeypatch, *, options=None, reservation=None, cancelled=None):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429")
    scope = RequestRetryScope(options or flags(), "/v1/chat/completions", "m", "")
    reservation = reservation or RetryTokenBucket(RetrySizing(100, .2, 3)).reserve(3, allow_borrow=True)
    recorded = []
    budget = RetryBudgetConfig()
    runtime = RequestRetryOrchestrator(
        scope, budget, reservation, RetryPolicy(rng=lambda a, b: 0),
        cancelled or (lambda: False),
    )
    runtime.record_final_failure = lambda b, e: recorded.append((b, e))
    return runtime, recorded


def test_deferred_error_recorded_once_when_retry_forbidden(monkeypatch):
    opts = replace(flags(), request_retry_same_route_enabled=False)
    runtime, recorded = _recording_runtime(monkeypatch, options=opts)
    error = RouteRefusal(429)

    def execute(backend):
        runtime.deferred_error = error
        raise error

    with pytest.raises(RouteRefusal):
        runtime.run(("a",), execute)
    assert recorded == [("a", error)]


def test_deferred_error_cleared_on_success(monkeypatch):
    runtime, recorded = _recording_runtime(monkeypatch)
    error = RouteRefusal(429)
    calls = []

    def execute(backend):
        calls.append(backend)
        if len(calls) == 1:
            runtime.deferred_error = error
            raise error

    runtime.run(("a",), execute)
    assert calls == ["a", "a"]
    assert recorded == []
    assert runtime.deferred_error is None


def test_deferred_error_recorded_when_cancelled_before_next_attempt(monkeypatch):
    cancelled = [False]
    runtime, recorded = _recording_runtime(monkeypatch, cancelled=lambda: cancelled[0])
    error = RouteRefusal(429)

    def execute(backend):
        runtime.deferred_error = error
        raise error

    def pause():
        cancelled[0] = True
        return True

    monkeypatch.setattr(runtime, "_pause", pause)
    runtime.run(("a",), execute)
    assert recorded == [("a", error)]


class _NoConsumeReservation:
    max_total_attempts = 3

    def consume(self) -> bool:
        return False

    def release_unused(self) -> int:
        return 0


def test_deferred_error_recorded_when_consume_fails(monkeypatch):
    runtime, recorded = _recording_runtime(
        monkeypatch, reservation=_NoConsumeReservation(),
    )
    error = RouteRefusal(429)

    def execute(backend):
        runtime.deferred_error = error
        raise error

    monkeypatch.setattr(runtime, "_pause", lambda: True)
    with pytest.raises(RouteRefusal):
        runtime.run(("a",), execute)
    assert recorded == [("a", error)]


def test_failover_records_source_route_once(monkeypatch):
    opts = flags(request_retry_failover_enabled=True)
    runtime, recorded = _recording_runtime(monkeypatch, options=opts)
    error = RouteRefusal(429)
    calls = []

    def execute(backend):
        calls.append(backend)
        if backend == "a":
            runtime.deferred_error = error
            raise error

    runtime.run(("a", "b"), execute)
    assert calls == ["a", "b"]
    assert recorded == [("a", error)]


def test_unexpected_exception_without_deferred_error_does_not_record(monkeypatch):
    runtime, recorded = _recording_runtime(monkeypatch)

    def execute(backend):
        raise RuntimeError("unexpected")

    with pytest.raises(RuntimeError):
        runtime.run(("a",), execute)
    assert recorded == []


def test_unexpected_exception_records_pending_deferred_error(monkeypatch):
    runtime, recorded = _recording_runtime(monkeypatch)
    error = RouteRefusal(429)

    def execute(backend):
        runtime.deferred_error = error
        raise RuntimeError("unexpected")

    with pytest.raises(RuntimeError):
        runtime.run(("a",), execute)
    assert recorded == [("a", error)]
