"""OpenCode Go retry facade: 429 retry, deferred circuit recording, ledger caps."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import passthrough_facade as facade
from core import request_retry_dispatch as dispatch
from core.operation_ledger import AttemptOptions, DurableOperationLedger
from core.request_retry_orchestrator import RequestRetryOrchestrator, failure_kind
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.resilience import RetryPolicy
from core.retry_policy_engine import RetryPolicyEngine, RetryPolicySettings
from core.retry_control import RetrySizing, RetryTokenBucket
from core.route_attempts import RouteRefusal
from core.route_cb_guard import get_route_cb
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import PreSendTransientError, RouteSpec


def _flags(**kwargs):
    return RequestRetryFlags(
        request_retry_orchestrator_enabled=True,
        request_retry_same_route_enabled=True,
        retry_replay_gate_fix_enabled=True,
        **kwargs,
    )


def _run(outcomes, monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    calls = []
    iterator = iter(outcomes)

    def execute(route):
        calls.append(route)
        result = next(iterator)
        if isinstance(result, BaseException):
            raise result

    scope = RequestRetryScope(_flags(), "/v1/chat/completions", "model", "")
    reservation = RetryTokenBucket(RetrySizing(100, 0.2, 3)).reserve(
        3, allow_borrow=True
    )
    runtime = RequestRetryOrchestrator(
        scope,
        RetryBudgetConfig(),
        reservation,
        RetryPolicy(rng=lambda _a, _b: 0),
        lambda: False,
    )
    runtime.run(("a",), execute)
    return calls


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_transient_http_statuses_are_retried_with_facade(monkeypatch, tmp_path, status):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429,502,503,504")
    error = RouteRefusal(status)
    if status == 502:
        error = RouteRefusal(
            502, response_body=b'{"error":{"code":"upstream_http_502"}}'
        )
    assert _run([error, None], monkeypatch, tmp_path) == ["a", "a"]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_permanent_client_errors_stay_forbidden_with_facade(
    monkeypatch, tmp_path, status
):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    with pytest.raises(RouteRefusal):
        _run([RouteRefusal(status)], monkeypatch, tmp_path)


def test_429_remains_forbidden_when_settings_exclude_it(monkeypatch, tmp_path):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "500")
    with pytest.raises(RouteRefusal):
        _run([RouteRefusal(429)], monkeypatch, tmp_path)
    assert _run([RouteRefusal(500), None], monkeypatch, tmp_path) == ["a", "a"]


@pytest.mark.parametrize("code", ["proxy_connect_failed", "upstream_unreachable"])
def test_new_502_codes_follow_facade_whitelist(code, monkeypatch, tmp_path):
    error = RouteRefusal(
        502, response_body=json.dumps({"error": {"code": code}}).encode()
    )
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429")
    assert failure_kind(error) == "forbidden"
    with pytest.raises(RouteRefusal):
        _run([error, None], monkeypatch, tmp_path)
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429,502")
    assert failure_kind(error) == "transport"
    monkeypatch.setenv("retry_policy_facade_enabled", "false")
    assert failure_kind(error) == "internal"


def test_generic_502_is_retryable_only_when_configured(monkeypatch):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429,502")
    assert failure_kind(RouteRefusal(502)) == "transport"
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429")
    assert failure_kind(RouteRefusal(502)) == "forbidden"


def test_generic_502_without_facade_stays_internal(monkeypatch):
    monkeypatch.setenv("retry_policy_facade_enabled", "false")
    assert failure_kind(RouteRefusal(502)) == "internal"


def _bare_runtime(monkeypatch, facade_enabled):
    monkeypatch.setenv(
        "retry_policy_facade_enabled", "true" if facade_enabled else "false"
    )
    scope = RequestRetryScope(_flags(), "/v1/chat/completions", "model", "")
    reservation = RetryTokenBucket(RetrySizing(100, 0.2, 3)).reserve(
        3, allow_borrow=True
    )
    return RequestRetryOrchestrator(
        scope,
        RetryBudgetConfig(),
        reservation,
        RetryPolicy(rng=lambda _a, _b: 0),
        lambda: False,
    )


def test_should_defer_failure_requires_facade(monkeypatch):
    disabled = _bare_runtime(monkeypatch, False)
    assert disabled.should_defer_failure(RouteRefusal(429)) is False
    enabled = _bare_runtime(monkeypatch, True)
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429")
    assert enabled.should_defer_failure(RouteRefusal(429)) is True


def test_retry_after_is_bounded_by_configured_max_delay():
    engine = RetryPolicyEngine(RetryPolicySettings(True, frozenset({429})))
    policy = RetryPolicy(
        max_attempts=3, base_delay_s=0, max_delay_s=10, rng=lambda _a, _b: 0
    )
    long_wait = RouteRefusal(429, (("Retry-After", "60"),))
    short_wait = RouteRefusal(429, (("Retry-After", "4"),))
    assert engine.delay_for_error(policy, 0, 85, long_wait) == 10
    assert engine.delay_for_error(policy, 0, 85, short_wait) == 4


def test_delay_for_error_without_error_keeps_computed_backoff():
    engine = RetryPolicyEngine(RetryPolicySettings(True, frozenset({429})))
    policy = RetryPolicy(
        max_attempts=3, base_delay_s=1, max_delay_s=10, rng=lambda _a, _b: 0
    )
    expected = policy.compute_delay(0, 85)
    assert engine.delay_for_error(policy, 0, 85, None) == expected


def _ledger_route(model_id, *, trusted=True, headers=None):
    from types import SimpleNamespace

    return SimpleNamespace(
        handler=SimpleNamespace(headers=headers or {}, path="/v1/chat/completions"),
        model_id=model_id,
        ingress=SimpleNamespace(raw=b"body", hub_auth_ok=trusted),
    )


def _ledger_reservation_cap(tmp_path, monkeypatch, model_id, route_patterns=None):
    from core.request_retry_budget import begin_ledger_request, ledger_request_scope

    monkeypatch.setenv("BRIDGE_DURABLE_RETRY_LEDGER", "1")
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_PATH", str(tmp_path / "ledger"))
    if route_patterns is not None:
        monkeypatch.setenv(
            "BRIDGE_OPERATION_LEDGER_NO_OPERATION_ID_ATTEMPT_ROUTES", route_patterns
        )
    with ledger_request_scope(_ledger_route(model_id)):
        return begin_ledger_request().max_total_attempts


def test_ledger_allows_authenticated_route_opt_in_without_operation_id(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3")
    assert (
        _ledger_reservation_cap(
            tmp_path / "default", monkeypatch, "opencode-go/deepseek-v4.1-flash"
        )
        == 1
    )
    assert (
        _ledger_reservation_cap(
            tmp_path / "opted",
            monkeypatch,
            "opencode-go/deepseek-v4.1-flash",
            "opencode-go/*",
        )
        == 3
    )
    assert (
        _ledger_reservation_cap(
            tmp_path / "other", monkeypatch, "other/model", "opencode-go/*"
        )
        == 1
    )


def test_ledger_allows_gemini_4_neon_via_the_plist_allowlist_value(
    tmp_path, monkeypatch
):
    """Повторяет ровно значение `deploy/launchd/com.user.dsh-hub-generation.plist.in`."""
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3")
    routes = "deepseek-v4.1-flash,gemini-4-neon"
    assert (
        _ledger_reservation_cap(
            tmp_path / "gemini", monkeypatch, "gemini-4-neon", routes
        )
        == 3
    )
    assert (
        _ledger_reservation_cap(
            tmp_path / "deepseek", monkeypatch, "deepseek-v4.1-flash", routes
        )
        == 3
    )
    assert (
        _ledger_reservation_cap(tmp_path / "other", monkeypatch, "other-model", routes)
        == 1
    )


def test_ledger_unauthenticated_stays_one_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_OPERATION_LEDGER_UNTRUSTED_ATTEMPT_CAP", "3")
    ledger = DurableOperationLedger(tmp_path / "ledger")
    options = AttemptOptions(trusted_caller=False)
    decision = ledger.begin_attempt("op", "route", "hash", options)
    assert (decision.allowed, decision.max_attempts) == (True, 1)
    assert ledger.mark_uncommitted_failure("op", "route")
    denied = ledger.begin_attempt("op", "route", "hash", options)
    assert not denied.allowed and denied.reason_code == "RETRY_BUDGET_EXHAUSTED"


def _route_and_specs():
    handler = SimpleNamespace(
        path="/v1/chat/completions",
        connection=None,
        headers={},
        _trace=SimpleNamespace(subagent_id=None),
    )
    host = SimpleNamespace(
        BACKENDS={}, _client_gone=lambda _: False, flag_enabled=lambda _: False
    )
    from core.http_post_routing import PostRoute

    route = PostRoute(
        SimpleNamespace(handler=handler, host=host),
        {},
        "test",
        "test",
        4,
        {"backend": "a"},
    )
    specs = (RouteSpec("a", "a", 100, 0),)
    return route, specs


@pytest.fixture
def dispatch_setup(monkeypatch, tmp_path):
    cfg = tmp_path / "dynamic.json"
    cfg.write_text(
        json.dumps(
            {
                key: True
                for key in (
                    "request_retry_orchestrator_enabled",
                    "request_retry_same_route_enabled",
                    "retry_replay_gate_fix_enabled",
                    "retry_bucket_cold_start_fix_enabled",
                    "retry_policy_facade_enabled",
                )
            }
        )
    )
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("BRIDGE_RETRY_BASE_DELAY_S", "0")
    monkeypatch.setenv("BRIDGE_TRANSPORT_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429,502,503,504")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_EVENTS", "false")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_SINGLE_ROUTE_PROTECTION", "true")
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    monkeypatch.setattr(facade, "prepare_post_body", lambda _r: None)
    route, specs = _route_and_specs()
    attempt = Mock(side_effect=[RouteRefusal(429), RouteRefusal(429)])
    monkeypatch.setattr(facade, "_attempt", attempt)
    monkeypatch.setattr(dispatch, "emit_route_failure", Mock())
    return route, specs, attempt


def test_429_does_not_poison_route_cb_before_attempts_exhausted(
    dispatch_setup, monkeypatch
):
    route, specs, attempt = dispatch_setup
    cb, _ = get_route_cb(facade._RUNTIME)
    recorded = []
    original = cb.record_failure

    def spy(key, outcome=None, lease=None, now=None):
        recorded.append(outcome.status if outcome is not None else None)
        return original(key, outcome, lease, now)

    monkeypatch.setattr(cb, "record_failure", spy)
    dispatch.run_request(route, specs, ports=facade)
    assert attempt.call_count == 2
    assert recorded == [429]


def test_single_route_count_uses_active_order(dispatch_setup):
    route, specs, attempt = dispatch_setup
    dispatch.run_request(route, specs, ports=facade)
    assert attempt.call_count == 2


def test_permanent_4xx_stays_forbidden_even_if_put_in_settings(monkeypatch):
    monkeypatch.setenv("retry_policy_facade_enabled", "true")
    monkeypatch.setenv("BRIDGE_RETRY_RETRYABLE_STATUSES", "429,400,401,403,404")
    engine = RetryPolicyEngine()
    assert 429 in engine.settings.retryable_statuses
    for status in (400, 401, 403, 404):
        assert engine.is_retryable_status(status) is False
        assert engine.kind_for_status(status) == "forbidden"


def test_429_retry_success_does_not_record_route_failure(dispatch_setup, monkeypatch):
    route, specs, attempt = dispatch_setup
    attempt.side_effect = [RouteRefusal(429), None]
    cb, _ = get_route_cb(facade._RUNTIME)
    recorded = []
    original = cb.record_failure

    def spy(key, outcome=None, lease=None, now=None):
        recorded.append(outcome.status if outcome is not None else None)
        return original(key, outcome, lease, now)

    monkeypatch.setattr(cb, "record_failure", spy)
    dispatch.run_request(route, specs, ports=facade)
    assert attempt.call_count == 2
    assert recorded == []


def test_non_route_error_kinds_are_stable():
    assert failure_kind(PreSendTransientError("connect failed")) == "presend"
    assert failure_kind(RuntimeError("boom")) == "internal"


def test_note_telemetry_reports_retries_and_fallbacks(monkeypatch):
    runtime = _bare_runtime(monkeypatch, True)
    runtime.attempts = 3
    runtime.fallback_count = 1
    updates = {}

    class Handler:
        def _telemetry_meta(self, **fields):
            updates.update(fields)

    runtime.note_telemetry(SimpleNamespace(handler=Handler()))
    assert updates == {"retry_count": 2, "fallback_count": 1}
