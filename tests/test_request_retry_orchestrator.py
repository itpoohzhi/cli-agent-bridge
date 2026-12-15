"""Request-owned retry budget and downstream semantic fences."""
import json
from dataclasses import replace

import pytest

from core.request_retry_scope import RequestRetryFlags, RequestRetryScope, semantic_frame
from core.request_retry_orchestrator import RequestRetryOrchestrator, RetryFailure
from core.retry_control import RetrySizing, RetryTokenBucket
from core.route_attempts import RouteRefusal
from core.route_health_policy import RetryBudgetConfig
from core.resilience import RetryPolicy


def flags(**kwargs):
    return replace(RequestRetryFlags(retry_replay_gate_fix_enabled=True), request_retry_orchestrator_enabled=True,
                   request_retry_same_route_enabled=True, **kwargs)


def runner(outcomes, *, routes=("a",), options=None, scope=None):
    calls = []
    iterator = iter(outcomes)
    scope = scope or RequestRetryScope(options or flags(), "/v1/chat/completions", "model", "")
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    reservation = bucket.reserve(3, allow_borrow=True)
    def execute(route):
        calls.append(route)
        result = next(iterator)
        if isinstance(result, BaseException):
            raise result
    runtime = RequestRetryOrchestrator(scope, RetryBudgetConfig(), reservation,
                                      RetryPolicy(rng=lambda a, b: 0), lambda: False)
    runtime.run(routes, execute)
    return calls


def test_single_route_retries():
    assert runner([RouteRefusal(503), None]) == ["a", "a"]


def test_common_budget_across_same_and_failover():
    opts = flags(request_retry_failover_enabled=True)
    assert runner([RouteRefusal(503), RouteRefusal(504), None], routes=("a", "b"), options=opts) == ["a", "b", "b"]


def test_bucket_borrow_is_bounded_and_repaid():
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    first = bucket.reserve(3, allow_borrow=True)
    assert first.reserved == 2 and bucket.tokens == -2
    assert bucket.reserve(3, allow_borrow=True).reserved == 0
    assert first.consume()
    first.release_unused()
    assert bucket.tokens == -1
    for _ in range(5):
        bucket.admit_primary()
    assert bucket.tokens == 0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429, 499])
def test_same_backend_forbidden(status):
    with pytest.raises(RouteRefusal):
        runner([RouteRefusal(status)])


def test_internal_502_is_not_transient():
    with pytest.raises(RouteRefusal):
        runner([RouteRefusal(502, response_body=b'{"error":{"code":"zero_canon_dirty_home"}}')])


def test_maybe_sent_default_denies():
    with pytest.raises(RetryFailure):
        runner([RetryFailure("maybe_sent")])


def test_empty_has_only_one_retry():
    with pytest.raises(RetryFailure):
        runner([RetryFailure("empty_result"), RetryFailure("empty_result")], options=flags(empty_result_detection_enabled=True))


@pytest.mark.parametrize("delta", [{"content":"hi"}, {"reasoning_content":"think"}, {"tool_calls":[{"index":0,"function":{"arguments":"{"}}]}, {"refusal":"no"}])
def test_semantic_delta_commits(delta):
    frame = ('data: '+json.dumps({"choices":[{"delta":delta}]})+'\n\n').encode()
    assert semantic_frame(frame)
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "model", "")
    scope.observe(frame)
    with pytest.raises(RouteRefusal):
        runner([RouteRefusal(503)], scope=scope)


@pytest.mark.parametrize("frame", [b': keepalive\n\n', b'data: [DONE]\n\n', b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'])
def test_control_frames(frame):
    assert not semantic_frame(frame)


def test_unknown_frame_is_committed():
    assert semantic_frame(b'event: mystery\ndata: {}\n\n')


def test_keepalive_headers_require_flag():
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "model", "")
    scope.headers_committed = True
    with pytest.raises(RouteRefusal):
        runner([RouteRefusal(503)], scope=scope)
    scope.flags = flags(retry_after_keepalive_headers_enabled=True)
    assert runner([RouteRefusal(503), None], scope=scope) == ["a", "a"]


def test_maybe_sent_explicit_stateless_replay(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent"))
    monkeypatch.setenv("maybe_sent_retry_enabled", "true")
    assert runner([RetryFailure("maybe_sent"), None], options=flags(maybe_sent_retry_enabled=True)) == ["a", "a"]


def test_maybe_sent_server_is_forbidden(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent"))
    monkeypatch.setenv("maybe_sent_retry_enabled", "true")
    scope = RequestRetryScope(flags(maybe_sent_retry_enabled=True), "/v1/chat/completions", "m", "")
    scope.execution_mode = "server"
    with pytest.raises(RetryFailure):
        runner([RetryFailure("maybe_sent")], scope=scope)


def test_bucket_concurrent_borrow_bound():
    from concurrent.futures import ThreadPoolExecutor
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    with ThreadPoolExecutor() as pool:
        reservations = list(pool.map(lambda _: bucket.reserve(3, allow_borrow=True), range(20)))
    assert sum(r.reserved for r in reservations) == 2
    assert bucket.tokens == -2


def test_deadline_requires_whole_attempt_and_delay():
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "m", "")
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    now = [0.0]
    retry = RequestRetryOrchestrator(scope, RetryBudgetConfig(), bucket.reserve(3, allow_borrow=True), RetryPolicy(rng=lambda a, b: b), lambda: False, clock=lambda: now[0])
    calls = []
    def execute(backend):
        calls.append(backend)
        now[0] = retry.deadline - retry.attempt_timeout_s
        raise RouteRefusal(503)
    with pytest.raises(RouteRefusal):
        retry.run(("a",), execute)
    assert calls == ["a"]


def test_cancelled_request_has_no_attempt():
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "m", "")
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    retry = RequestRetryOrchestrator(scope, RetryBudgetConfig(), bucket.reserve(3, allow_borrow=True), RetryPolicy(), lambda: True)
    calls = []
    retry.run(("a",), calls.append)
    assert calls == []


def test_maybe_sent_killswitch_rechecked_after_pause(monkeypatch, tmp_path):
    import core.request_retry_orchestrator as owner
    enabled = [True]
    monkeypatch.setattr(owner, "flag_enabled", lambda key: enabled[0])
    scope = RequestRetryScope(flags(maybe_sent_retry_enabled=True), "/v1/chat/completions", "m", "")
    bucket = RetryTokenBucket(RetrySizing(100, .2, 3))
    reservation = bucket.reserve(3, allow_borrow=True)
    retry = RequestRetryOrchestrator(scope, RetryBudgetConfig(), reservation, RetryPolicy(), lambda: False)
    def pause():
        enabled[0] = False
        return True
    monkeypatch.setattr(retry, "_pause", pause)
    calls = []
    def execute(backend):
        calls.append(backend)
        raise RetryFailure("maybe_sent")
    with pytest.raises(RetryFailure):
        retry.run(("a",), execute)
    assert calls == ["a"]
    assert reservation.release_unused() == 2


def test_original_sliding_deadline_is_not_reset_between_attempts():
    from core.passthrough_sliding_window import SlidingDeadline
    from core.request_retry_transport import bind_scoped_deadline
    from types import SimpleNamespace
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "m", "")
    first, second = SlidingDeadline(40), SlidingDeadline(100)
    sink = SimpleNamespace(scope=scope)
    assert bind_scoped_deadline(sink, first) is first
    assert bind_scoped_deadline(sink, second) is first
    assert scope.retry_deadline(85) == 40
    first.deadline_s = 60
    assert scope.retry_deadline(85) == 60


def test_open_circuit_body_does_not_consume_retry_tokens(monkeypatch):
    scope = RequestRetryScope(flags(), "/v1/chat/completions", "m", "")
    reservation = RetryTokenBucket(RetrySizing(100, .2, 3)).reserve(3, allow_borrow=True)
    retry = RequestRetryOrchestrator(scope, RetryBudgetConfig(), reservation, RetryPolicy(), lambda: False)
    calls = []
    def execute(backend):
        calls.append(backend)
        raise RouteRefusal(503, response_body=b'{"error":{"code":"all_routes_open"}}')
    def forbidden_pause():
        pytest.fail("open circuits must not wait for a same-route retry")
    monkeypatch.setattr(retry, "_pause", forbidden_pause)
    with pytest.raises(RouteRefusal):
        retry.run(("a",), execute)
    assert calls == ["a"]
    assert reservation.release_unused() == 2


def _recording_runtime(monkeypatch, *, options=None, reservation=None, cancelled=None):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429")
    scope = RequestRetryScope(options or flags(), "/v1/chat/completions", "m", "")
    reservation = reservation or RetryTokenBucket(RetrySizing(100, .2, 3)).reserve(3, allow_borrow=True)
    recorded = []
    budget = RetryBudgetConfig()
    runtime = RequestRetryOrchestrator(
        scope, budget, reservation, RetryPolicy(rng=lambda a, b: 0),
        cancelled or (lambda: False), record_final_failure=lambda b, e: recorded.append((b, e)),
    )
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
