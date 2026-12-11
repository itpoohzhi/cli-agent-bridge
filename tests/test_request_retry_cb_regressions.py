"""PR #277: request retry must preserve circuit admission and refusal contracts."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import passthrough_facade as facade
from core import request_retry_dispatch as dispatch
from core.http_post_routing import PostRoute
from core.quota_classifier import QuotaRules
from core.retry_control import RouteCandidate
from core.route_attempts import RouteFailover, RouteRefusal
from core.route_cb import RouteCB, resolve_provider
from core.route_cb_guard import acquire_cb_guard, get_route_cb
from core.route_cb_policy import FailureOutcome, RouteCBConfig
from core.routing_contract import RouteSpec


@pytest.fixture
def setup_request(monkeypatch, tmp_path):
    cfg = tmp_path / "dynamic.json"
    cfg.write_text(json.dumps({key: True for key in (
        "request_retry_orchestrator_enabled", "request_retry_same_route_enabled",
        "retry_replay_gate_fix_enabled", "retry_bucket_cold_start_fix_enabled",
        "request_retry_failover_enabled",
    )}))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("BRIDGE_RETRY_BASE_DELAY_S", "0")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_EVENTS", "false")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_SINGLE_ROUTE_PROTECTION", "false")
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    handler = SimpleNamespace(path="/v1/chat/completions", connection=None, headers={},
                              _trace=SimpleNamespace(subagent_id=None))
    host = SimpleNamespace(BACKENDS={}, _client_gone=lambda _: False, flag_enabled=lambda _: False)
    route = PostRoute(SimpleNamespace(handler=handler, host=host), {}, "test", "test", 4, {"backend": "a"})
    attempt, failure = Mock(), Mock()
    monkeypatch.setattr(facade, "_attempt", attempt)
    monkeypatch.setattr(dispatch, "emit_route_failure", failure)
    specs = tuple(RouteSpec(b, b, 100, 0) for b in ("a", "b"))
    return route, specs, attempt, failure


def open_routes(route, specs):
    cb, _ = get_route_cb(facade._RUNTIME)
    for spec in specs:
        key = (resolve_provider(route, spec), route.model_id, spec.backend)
        for _ in range(3):
            cb.record_failure(key, FailureOutcome(status=503, route_count=2))
    return cb


def test_single_route_protection_reaches_real_dispatch(setup_request, monkeypatch):
    route, specs, attempt, failure = setup_request
    monkeypatch.setenv("BRIDGE_ROUTE_CB_SINGLE_ROUTE_PROTECTION", "true")
    open_routes(route, specs[:1])
    facade._dispatch(route)
    attempt.assert_called_once()
    failure.assert_not_called()


def test_blocked_single_route_has_structured_response_without_retry(setup_request, monkeypatch):
    route, specs, attempt, failure = setup_request
    open_routes(route, specs[:1])
    pause = Mock(return_value=True)
    monkeypatch.setattr(dispatch.RequestRetryOrchestrator, "_pause", pause)
    facade._dispatch(route)
    attempt.assert_not_called()
    pause.assert_not_called()
    error = failure.call_args.args[1]
    assert error.status_code == 503
    assert error.error_code == "all_routes_open"
    assert json.loads(error.response_body)["error"]["code"] == "all_routes_open"
    assert 0 < int(dict(error.response_headers)["Retry-After"]) <= 90
    assert error.retry_after == dict(error.response_headers)["Retry-After"]


def test_open_route_fails_over_to_healthy_backend(setup_request, monkeypatch):
    route, specs, attempt, failure = setup_request
    monkeypatch.setenv("BRIDGE_ROUTE_CB_SINGLE_ROUTE_PROTECTION", "true")
    open_routes(route, specs[:1])
    dispatch.run_request(route, specs, ports=facade)
    attempt.assert_called_once()
    assert attempt.call_args.args[1].backend == "b"
    failure.assert_not_called()


def test_exhausted_open_routes_never_retry_last_route(setup_request, monkeypatch):
    route, specs, attempt, failure = setup_request
    open_routes(route, specs)
    acquire = Mock(wraps=dispatch.acquire_cb_guard)
    monkeypatch.setattr(dispatch, "acquire_cb_guard", acquire)
    dispatch.run_request(route, specs, ports=facade)
    assert acquire.call_count == 2
    attempt.assert_not_called()
    error = failure.call_args.args[1]
    assert error.error_code == "all_routes_open"
    assert int(dict(error.response_headers)["Retry-After"]) > 0


@pytest.mark.parametrize("code", ["slot_lease_timeout", "slot_wait_queue_full", "admission_backpressure"])
@pytest.mark.parametrize("trusted", [True, False])
def test_local_pressure_does_not_open_unprotected_cb(code, trusted):
    cb = RouteCB(RouteCBConfig(failure_threshold=1, single_route_protect=False))
    key = ("provider", "model", "backend")
    guard = acquire_cb_guard((cb, None), RouteCandidate("r", "o", "n", "s", "i"), key, 1000, 2)
    error = RouteRefusal(503)
    error.error_code, error.local_trusted = code, trusted
    guard.record_error(error, SimpleNamespace(), RouteFailover(), QuotaRules.from_config(env={}))
    lease = cb.try_acquire(key, route_count=2)
    assert (lease is not None) is trusted
    cb.release_lease(lease)


def test_backpressure_detail_is_not_recordable():
    cb = RouteCB(RouteCBConfig(failure_threshold=1))
    key = ("p", "m", "b")
    assert cb.record_failure(key, FailureOutcome(status=503, detail="admission_backpressure", reason="http_503")) == "ignored"
    lease = cb.try_acquire(key)
    assert lease is not None
    cb.release_lease(lease)


@pytest.mark.parametrize("value", [0, -3])
def test_blocked_refusal_retry_after_is_clamped_to_one(value):
    guard = SimpleNamespace(quota_refusal=None, key=("p", "m", "b"),
                            route_cb=SimpleNamespace(retry_after_s=Mock(return_value=value)))
    error = dispatch._blocked_refusal(guard, 1000.0)
    assert dict(error.response_headers)["Retry-After"] == "1"
    assert error.retry_after == "1"


@pytest.mark.parametrize(("value", "expected"), [(0.2, "1"), (1.2, "2"), (2.0, "2"), (None, "1"), ("n/a", "1"), (float("nan"), "1"), (float("inf"), "1")])
def test_blocked_refusal_retry_after_rounds_fractions_up(value, expected):
    guard = SimpleNamespace(quota_refusal=None, key=("p", "m", "b"),
                            route_cb=SimpleNamespace(retry_after_s=Mock(return_value=value)))
    error = dispatch._blocked_refusal(guard, 1000.0)
    assert dict(error.response_headers)["Retry-After"] == expected
    assert error.retry_after == expected


def test_route_cb_policy_stays_pure_of_backpressure_imports():
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parents[1] / "core/route_cb_policy.py").read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
    assert not imported & {"core.local_backpressure", "core.refusal_error_view"}
