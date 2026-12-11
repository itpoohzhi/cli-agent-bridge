"""Hub dispatch and downstream boundary integration without loopback sockets."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import passthrough_facade as facade
from core.http_post_routing import PostRoute
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink, native_result
from core.request_retry_orchestrator import RetryFailure
from core.route_attempts import AttemptState, RouteRefusal
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import RouteSpec
from core.backend_adapter import TurnResult
from core.stdio_resident.turn_error_sse import ResidentTurnError


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    cfg = tmp_path / "dynamic_config.json"
    cfg.write_text(json.dumps({f: True for f in ("request_retry_orchestrator_enabled", "request_retry_same_route_enabled", "retry_replay_gate_fix_enabled", "retry_bucket_cold_start_fix_enabled", "empty_result_detection_enabled")}))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("BRIDGE_RETRY_BASE_DELAY_S", "0")
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
    return cfg


def route():
    handler = SimpleNamespace(path="/v1/chat/completions", headers={}, connection=None,
                              _trace=SimpleNamespace(subagent_id=None))
    host = SimpleNamespace(BACKENDS={}, _client_gone=lambda c: False, flag_enabled=lambda f: False)
    ingress = SimpleNamespace(handler=handler, host=host)
    return PostRoute(ingress, {}, "test", "test", 4, {"backend": "a"})


def test_real_single_dispatch_uses_owner(enabled, monkeypatch):
    from core import request_retry_dispatch as dispatch
    r, calls = route(), []
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    def execute(r, spec, body, runtime, policy, ports, route_count):
        calls.append(spec.backend)
        if len(calls) == 1:
            raise RouteRefusal(503)
    monkeypatch.setattr(dispatch, "_execute", execute)
    facade._dispatch(r)
    assert calls == ["a", "a"]
    assert r.handler._request_retry_scope is None


def test_multi_route_shared_cap(enabled, monkeypatch):
    from core import request_retry_dispatch as dispatch
    data = json.loads(enabled.read_text())
    data["request_retry_failover_enabled"] = True
    enabled.write_text(json.dumps(data))
    r, calls = route(), []
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    monkeypatch.setattr(dispatch, "emit_route_failure", lambda *a: None)
    def execute(r, spec, body, runtime, policy, ports, route_count):
        calls.append(spec.backend)
        raise RouteRefusal(503)
    monkeypatch.setattr(dispatch, "_execute", execute)
    specs = tuple(RouteSpec(b, b, 100, 0) for b in ("a", "b", "c", "d"))
    dispatch.run_request(r, specs, ports=facade)
    assert calls == ["a", "b", "c"]


def test_flags_off_single_legacy_path(monkeypatch, tmp_path):
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing"))
    r, calls = route(), []
    monkeypatch.setattr(facade, "dispatch_scoped_single", lambda *a: calls.append("legacy"))
    facade._dispatch(r)
    assert calls == ["legacy"]


def test_replay_empty_effort_checks_effects(enabled):
    r = route()
    assert facade._replay_gate(r, AttemptState(status_code=503), RetryBudgetConfig())
    assert not facade._replay_gate(r, AttemptState(status_code=503, tool_side_effects=True), RetryBudgetConfig())
    assert not facade._replay_gate(r, AttemptState(status_code=503, committed=True), RetryBudgetConfig())


def make_sink(**flags):
    inner = Mock()
    inner.start.side_effect = lambda *a: None
    inner.write.side_effect = lambda *a: None
    scope = RequestRetryScope(replace(RequestRetryFlags(), **flags), "/v1/chat/completions", "m", "")
    sink = RequestAttemptSink(inner, scope)
    sink.start(200, [("Content-Type", "text/event-stream")])
    return sink, inner, scope


def test_empty_done_not_delivered():
    sink, inner, _ = make_sink(empty_result_detection_enabled=True)
    sink.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
    sink.write(b'data: [DONE]\n\n')
    with pytest.raises(RetryFailure):
        sink.finish()
    inner.start.assert_not_called()
    inner.write.assert_not_called()


def test_commit_is_before_failed_write():
    sink, inner, scope = make_sink()
    def write(data):
        assert scope.content_committed
        raise OSError("client gone")
    inner.write.side_effect = write
    with pytest.raises(OSError):
        sink.write(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
    assert scope.content_committed


def test_keepalive_then_success_has_one_header():
    sink, inner, scope = make_sink()
    sink.write(b': keepalive\n\n')
    assert scope.headers_committed and not scope.content_committed
    second = RequestAttemptSink(inner, scope)
    second.start(200, [("Content-Type", "text/event-stream")])
    second.write(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
    second.finish()
    inner.start.assert_called_once()


def test_qoder_zero_usage_with_content_is_success():
    sink, _, scope = make_sink(empty_result_detection_enabled=True)
    sink.write(b'data: {"choices":[{"delta":{"content":"x"}}],"usage":{"total_tokens":0}}\n\n')
    sink.finish()
    assert scope.content_committed


def test_native_empty_usage_independent():
    _, _, scope = make_sink(empty_result_detection_enabled=True)
    handler = SimpleNamespace(_request_retry_scope=scope)
    native_result(handler, TurnResult(state="done", text="x"))
    with pytest.raises(ResidentTurnError) as error:
        native_result(handler, TurnResult(state="done"))
    assert error.value.response.code == "empty_result"


def test_resident_terminal_empty_before_history_commit():
    from core.request_retry_resident import check_empty_terminal
    from core.stdio_resident.runtime_types import ResidentStreamError
    check_empty_terminal({}, False)
    check_empty_terminal({"_retry_empty_result_detection_enabled": True}, True)
    with pytest.raises(ResidentStreamError) as error:
        check_empty_terminal({"_retry_empty_result_detection_enabled": True}, False)
    assert error.value.code == "empty_result"


def test_no_retry_headers_preserved():
    from core.passthrough_turn_store import passthrough_headers
    handler = SimpleNamespace(headers={"X-Test": "v"})
    host = SimpleNamespace(REQUEST_ATTRIBUTION_ENABLED=False)
    call = SimpleNamespace(hub_auth_ok=False)
    headers = passthrough_headers(handler, host, call)
    assert headers["X-Bridge-No-Retry"] == headers["X-Georouter-No-Retry"] == "1"


def test_passthrough_early_headers_accept_only_flag():
    from core.passthrough_precommit import PrecommitSink
    sink, inner, scope = make_sink()
    sink.accepts_presend_errors = True
    wrapped = PrecommitSink(sink, True, lambda *a, **k: "", RuntimeError)
    scope.headers_committed = True
    wrapped.coordinator.headers_committed = True
    assert not wrapped.accepts_presend_errors
    scope.flags = replace(scope.flags, retry_after_keepalive_headers_enabled=True)
    assert wrapped.accepts_presend_errors
    scope.commit()
    assert not wrapped.accepts_presend_errors


def test_fleet_every_model_enters_same_request_owner(enabled, monkeypatch):
    from pathlib import Path
    from core import request_retry_dispatch as dispatch
    fleet = json.loads((Path(__file__).parents[1] / "fleet.json").read_text())
    models = {entry["id"]: entry for entry in fleet["models"]}
    seen = {}
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    monkeypatch.setattr(facade, "_eligible", lambda *a: True)
    monkeypatch.setattr(facade, "selected_route_allowed", lambda r: True)
    def execute(r, spec, body, runtime, policy, ports, route_count):
        seen[r.model_id] = seen.get(r.model_id, 0) + 1
        if seen[r.model_id] == 1:
            raise RouteRefusal(503)
    monkeypatch.setattr(dispatch, "_execute", execute)
    monkeypatch.setattr(dispatch.RetryPolicy, "compute_delay", lambda *a: 0.0)
    for model, config in models.items():
        monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())
        r = route()
        r.model_id = model
        r.model = dict(config)
        r.host.flag_enabled = lambda f: True
        r.ingress.transport_controls = {}
        facade._dispatch(r)
    assert set(seen) == set(models)
    assert all(attempts == 2 for attempts in seen.values())


@pytest.mark.parametrize("error", [OSError("reset"), TimeoutError("timeout"), EOFError("eof")])
def test_open_response_surfaces_maybe_sent(enabled, monkeypatch, error):
    from core import passthrough_adapter_runtime as transport
    from core.v2_attempt import DeliveryState
    runtime = object.__new__(transport._RequestRuntime)
    runtime.adapter = Mock()
    runtime.exchange = SimpleNamespace(path="/v1/chat/completions", raw_body=b"{}", headers={}, request={}, sink=SimpleNamespace(scope=object(), client_gone=lambda: False))
    runtime.delivery = DeliveryState.MAYBE_SENT
    runtime.slide = object()
    runtime.open_deadline = 1
    runtime.internal = False
    runtime.computed_upstream_headers = {}
    runtime._check = lambda: None
    runtime._is_timeout_error = lambda e: isinstance(e, TimeoutError)
    monkeypatch.setattr(transport, "fsm_enabled", lambda: False)
    def fail(*a):
        raise error
    monkeypatch.setattr(transport.passthrough_precommit, "open_response", fail)
    with pytest.raises(RetryFailure) as failure:
        runtime.open_response()
    assert failure.value.kind == "maybe_sent"
    assert failure.value.__cause__ is error
    runtime.adapter._fail_io.assert_not_called()


def test_single_route_retains_generation_params(enabled, monkeypatch):
    from core import request_retry_dispatch as dispatch
    r, selected_params = route(), []
    r.model["params"] = {"temperature": .2}
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    def execute(r, spec, body, runtime, policy, ports, route_count):
        selected, _ = facade._selected(r, spec)
        selected_params.append(selected.model["params"])
    monkeypatch.setattr(dispatch, "_execute", execute)
    facade._dispatch(r)
    assert selected_params == [{"temperature": .2}]


def test_replay_gate_server_plan_fences_empty_effort(enabled):
    r = route()
    r.handler._exec_plan = SimpleNamespace(execution_mode="server")
    assert not facade._replay_gate(r, AttemptState(status_code=503), RetryBudgetConfig())


def test_rollout_one_extra_attempt_is_configuration(enabled, monkeypatch):
    from core import request_retry_dispatch as dispatch
    r, calls = route(), []
    monkeypatch.setenv("BRIDGE_TRANSPORT_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(facade, "prepare_post_body", lambda r: None)
    monkeypatch.setattr(dispatch, "emit_route_failure", lambda *a: None)
    def execute(r, spec, body, runtime, policy, ports, route_count):
        calls.append(spec.backend)
        raise RouteRefusal(503)
    monkeypatch.setattr(dispatch, "_execute", execute)
    facade._dispatch(r)
    assert calls == ["a", "a"]
