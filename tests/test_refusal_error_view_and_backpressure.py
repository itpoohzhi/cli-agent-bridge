"""Trust boundary regressions across transport, CB and terminal quarantine seams."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from core.local_backpressure import (
    build_local_backpressure_refusal,
    is_trusted_local_backpressure,
)
from core.passthrough_adapter_runtime import PassthroughRouteRefusal, _RequestRuntime
from core.passthrough_turn_store import (
    flush_terminal,
    note_attempt_error,
    record_outcome,
)
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker
from core.quota_classifier import QuotaRules
from core.refusal_error_view import extract_refusal_error_view, is_loopback_base_url
from core.refusal_policy import (
    emit_local_refusal,
    is_canonical_local_refusal,
    quarantine_sink_view,
    transport_refusal,
)
from core.retry_control import RouteCandidate
from core.route_attempts import RouteFailover, RouteRefusal
from core.route_cb import RouteCB
from core.route_cb_guard import acquire_cb_guard
from core.route_cb_legacy import legacy_failure_action
from core.route_cb_policy import RouteCBConfig
from core.v2_attempt import DeliveryState


def _error(
    code: str = "admission_overloaded", *, status: int = 429
) -> PassthroughRouteRefusal:
    body = json.dumps(
        {"error": {"code": code, "message": code, "retry_after_s": 7}}
    ).encode()
    return PassthroughRouteRefusal(
        status,
        (("X-Bridge-Error-Scope", "local_backpressure"),)
        if code == "admission_overloaded"
        else (),
        body,
    )


@pytest.mark.parametrize("trusted,expected", [(True, "ignore"), (False, "quota")])
def test_legacy_local_backpressure_trust_boundary(trusted: bool, expected: str) -> None:
    raw_local = _error()
    raw_local.local_trusted = trusted  # pyright: ignore[reportAttributeAccessIssue]
    assert legacy_failure_action(raw_local, RouteFailover()) == expected


def test_extraction_priority_scope_and_retry() -> None:
    error: Any = _error()
    error.response_headers = (
        ("rEtRy-AfTeR", "12.5"),
        ("x-bridge-error-scope", " LOCAL_BACKPRESSURE "),
    )
    error.error_code = "slot_lease_timeout"
    view = extract_refusal_error_view(error, local_trusted=True)
    assert (
        view.error_code,
        view.error_message,
        view.scope,
        view.retry_after_s,
        view.local_trusted,
    ) == (
        "slot_lease_timeout",
        "admission_overloaded",
        "local_backpressure",
        12.5,
        True,
    )
    del error.error_code
    assert extract_refusal_error_view(error).error_code == "admission_overloaded"
    error.response_body = (
        b'{"error":{"type":"quota","message":"limited","retry_after_s":4}}'
    )
    error.response_headers = (("Retry-After", "nan"),)
    view = extract_refusal_error_view(error)
    assert (view.error_code, view.error_message, view.retry_after_s) == (
        "quota",
        "limited",
        4,
    )
    error.response_body = b"broken"
    view = extract_refusal_error_view(error)
    assert (view.error_code, view.error_message, view.retry_after_s) == ("", "", None)


@pytest.mark.parametrize("raw", ["nan", "inf", "-1", True, None])
def test_invalid_retry_values(raw: object) -> None:
    error = RouteRefusal(
        503, (), json.dumps({"error": {"retry_after_s": raw}}).encode()
    )
    assert extract_refusal_error_view(error).retry_after_s is None


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://127.0.0.1:9887", True),
        ("http://[::1]:90", True),
        ("http://localhost", True),
        ("https://api.example.com", False),
        ("http://localhost.evil", False),
        (None, False),
    ],
)
def test_loopback_boundary(url: str | None, expected: bool) -> None:
    assert is_loopback_base_url(url) is expected


def _lossless_502(
    *,
    local_trusted: bool,
    out_bytes: object = 0,
    chunks: object = 0,
    pre_commit: object = True,
) -> RouteRefusal:
    body = json.dumps(
        {
            "error": {
                "message": "agy_error",
                "x_lossless_failure": {
                    "reason": "pre_turn_startup_failed",
                    "pre_commit": pre_commit,
                    "out_bytes": out_bytes,
                    "chunks_delivered": chunks,
                },
            }
        }
    ).encode()
    error = RouteRefusal(502, (), body)
    error.local_trusted = local_trusted  # pyright: ignore[reportAttributeAccessIssue]
    return error


def test_precommit_proven_only_for_trusted_loopback_zero_delivery() -> None:
    assert (
        extract_refusal_error_view(_lossless_502(local_trusted=True)).precommit_proven
        is True
    )


@pytest.mark.parametrize(
    "error",
    [
        _lossless_502(local_trusted=False),
        _lossless_502(local_trusted=True, out_bytes=1),
        _lossless_502(local_trusted=True, chunks=1),
        _lossless_502(local_trusted=True, pre_commit=False),
        _lossless_502(local_trusted=True, out_bytes="0"),
        _lossless_502(local_trusted=True, chunks=True),
    ],
)
def test_precommit_proven_is_fail_closed_on_any_unproven_fact(
    error: RouteRefusal,
) -> None:
    assert extract_refusal_error_view(error).precommit_proven is False


def test_precommit_proven_false_without_x_lossless_failure_body() -> None:
    error = RouteRefusal(502, (), b'{"error":{"code":"zero_canon_dirty_home"}}')
    error.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    assert extract_refusal_error_view(error).precommit_proven is False


def _route(tmp_path: Path) -> Any:
    state = tmp_path / "qv2"
    state.mkdir()
    hard = state / "he.json"
    hard.write_text('{"version":1,"entries":{}}')
    settings = QuarantineV2Settings.from_env(
        {
            "BRIDGE_QUARANTINE_V2_STATE_DIR": str(state),
            "BRIDGE_QUARANTINE_V2_HARD_EXCLUDE_PATH": str(hard),
        }
    )
    host = SimpleNamespace(
        _PENALTY_TRACKER=QuarantineV2Tracker(settings),
        _passthrough_discard_reason=lambda *_: "",
    )
    handler = SimpleNamespace(
        _terminal_pending=None,
        _transport_attempt=object(),
        _trace=SimpleNamespace(request_id="req"),
        _current_lease=lambda: Mock(),
    )
    return SimpleNamespace(host=host, handler=handler, model_id="m")


def _records(route: Any) -> Any:
    return route.host._PENALTY_TRACKER.get_quarantine_payload()["v2"]["records"]


def test_slot_lease_timeout_does_not_penalize(tmp_path: Path) -> None:
    route = _route(tmp_path)
    error: Any = RouteRefusal(503)
    error.error_code, error.local_trusted = "slot_lease_timeout", True
    note_attempt_error(route, "bridge", error)
    flush_terminal(route)
    assert not _records(route)


@pytest.mark.parametrize(
    "url,code,local",
    [
        ("http://127.0.0.1:9887", "admission_overloaded", True),
        (None, "admission_overloaded", True),
        ("https://api.example.com", "admission_overloaded", False),
        ("https://api.example.com", "insufficient_quota", False),
    ],
)
def test_transport_cb_quarantine(
    tmp_path: Path,
    url: str | None,
    code: str,
    local: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = _route(tmp_path)
    raw = _error(code)
    raw.local_trusted = local  # pyright: ignore[reportAttributeAccessIssue]
    error = raw if url is None else transport_refusal(raw, url)
    assert is_trusted_local_backpressure(extract_refusal_error_view(error)) is local
    cb = RouteCB(
        RouteCBConfig(enabled=True, failure_threshold=1, single_route_protect=True)
    )
    key = ("provider", "m", "bridge")
    candidate = RouteCandidate("r", "origin", "node", "scope", "id")
    guard = acquire_cb_guard((cb, None), candidate, key, 1000, route_count=1)
    if local:
        monkeypatch.setattr(
            "core.route_cb_guard.classify_429",
            Mock(side_effect=AssertionError("quota cache must not be touched")),
        )
        assert (
            guard._route_error_details(
                error, route.host, QuotaRules.from_config(env={})
            )[2]
            == "admission_backpressure"
        )
    recorded = guard.record_error(
        error, route.host, RouteFailover(), QuotaRules.from_config(env={})
    )
    assert recorded is not None
    if local:
        assert recorded.status_code == 503
        assert dict(recorded.response_headers)["Retry-After"] == "7"
        assert dict(recorded.response_headers)["Content-Length"] == str(
            len(recorded.response_body)
        )
        assert getattr(recorded, "retry_after", None) == "7"
        assert (
            extract_refusal_error_view(recorded).error_code == "admission_backpressure"
        )
        assert cb.try_acquire(key, route_count=1) is not None
    else:
        assert recorded.status_code == 429
        assert cb.try_acquire(key, route_count=1) is None
    sink = SimpleNamespace(status=429, _client_gone_flag=False, error_type=lambda: "")
    record_outcome(route.handler, route.host, sink, "m", ("bridge", recorded))
    flush_terminal(route)
    assert bool(_records(route)) is not local


@pytest.mark.parametrize(
    "extra_headers", [(), (("content-length", "0"), ("CONTENT-LENGTH", "999"))]
)
def test_nonrouting_local_response_is_canonical(
    extra_headers: tuple[tuple[str, str], ...],
) -> None:
    refusal = transport_refusal(_error(), "http://127.0.0.1:9887")
    refusal.response_headers = (*refusal.response_headers, *extra_headers)
    sink = Mock()
    assert emit_local_refusal(refusal, sink)
    assert is_canonical_local_refusal(refusal)
    assert sink.start.call_args.args[0] == 503
    lengths = [
        value
        for name, value in sink.start.call_args.args[1]
        if name.lower() == "content-length"
    ]
    assert lengths == [str(len(refusal.response_body))]
    assert (
        json.loads(sink.write.call_args.args[0])["error"]["code"]
        == "admission_backpressure"
    )
    assert build_local_backpressure_refusal("slot_lease_timeout", 0.1)[1][1] == (
        "Retry-After",
        "1",
    )


@pytest.mark.parametrize(
    "trusted,status,code",
    [
        (False, 503, "admission_backpressure"),
        (True, 429, "admission_backpressure"),
        (True, 503, "admission_overloaded"),
    ],
)
def test_noncanonical_local_refusal(trusted: bool, status: int, code: str) -> None:
    error = _error(code, status=status)
    error.local_trusted = trusted  # pyright: ignore[reportAttributeAccessIssue]
    assert not is_canonical_local_refusal(error)


@pytest.mark.parametrize("routing", [False, True])
@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("is_refusal", [False, True])
def test_runtime_normalizes_before_respond_or_raise(
    routing: bool,
    remote: bool,
    is_refusal: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = (
        PassthroughRouteRefusal(503, (), b"upstream outage") if remote else _error()
    )
    sink = SimpleNamespace(accepts_presend_errors=routing, start=Mock(), write=Mock())
    runtime: Any = object.__new__(_RequestRuntime)
    runtime.adapter = SimpleNamespace(
        config={
            "base_url": "https://api.example.com" if remote else "http://127.0.0.1:9887"
        },
        _read_presend_body=lambda _: original.response_body,
        _response_headers=lambda _: original.response_headers,
        _emit_response=Mock(return_value=True),
    )
    runtime.exchange = SimpleNamespace(sink=sink)
    runtime.delivery = DeliveryState.NOT_SENT
    runtime.attempt_index = 0
    runtime.open_deadline = float("inf")
    runtime.response = SimpleNamespace(status=original.status_code)
    runtime._check = lambda: None
    # Isolate the runtime decision from the presend classifier's failover policy.
    monkeypatch.setattr(
        "core.passthrough_adapter_runtime.evaluate_presend_candidate",
        lambda *_: SimpleNamespace(is_refusal=is_refusal, body=original.response_body),
    )
    if remote and not (routing and is_refusal):
        runtime.respond()
        runtime.adapter._emit_response.assert_called_once_with(
            runtime.response, sink, (b"upstream outage", False)
        )
        assert runtime.successful is True
        sink.start.assert_not_called()
        sink.write.assert_not_called()
    elif routing:
        with pytest.raises(PassthroughRouteRefusal) as caught:
            runtime.respond()
        assert caught.value.status_code == 503
        assert dict(caught.value.response_headers).get("Retry-After") == (
            None if remote else "7"
        )
        assert dict(caught.value.response_headers)["Content-Length"] == str(
            len(caught.value.response_body)
        )
        runtime.adapter._emit_response.assert_not_called()
    else:
        runtime.respond()
        assert sink.start.call_args.args[0] == 503
        assert (
            json.loads(sink.write.call_args.args[0])["error"]["upstream_code"]
            == "admission_overloaded"
        )


def test_runtime_fsm_classifies_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    rt: Any = object.__new__(_RequestRuntime)
    rt.slide, rt.exchange, rt._fsm = (
        SimpleNamespace(deadline_s=float("inf")),
        SimpleNamespace(window=None, sink=Mock(client_gone=lambda: False)),
        Mock(classify_timeout=Mock(return_value=True)),
    )
    monkeypatch.setattr("core.passthrough_adapter_runtime.fsm_enabled", lambda: True)
    assert rt._is_timeout_error(TimeoutError()) is True


def test_successful_sink_keeps_empty_error_reason() -> None:
    view = quarantine_sink_view(SimpleNamespace(status=200), "")
    assert view.status == 200 and view.error_type() == ""


@pytest.mark.parametrize(
    "scope,message,trusted,expected",
    [
        ("local_backpressure", "other", True, True),
        ("local_backpressure", "other", False, False),
        ("", "admission_queue_timeout", True, True),
        ("", "admission_queue_timeout", False, False),
        ("", "normal failure", True, False),
    ],
)
def test_independent_local_backpressure_markers(
    scope: str, message: str, trusted: bool, expected: bool
) -> None:
    from core.refusal_error_view import RefusalErrorView

    view = RefusalErrorView(429, "other", message, scope, None, trusted)
    assert is_trusted_local_backpressure(view) is expected


@pytest.mark.parametrize(
    "retry,expected",
    [
        (None, 8),
        (0.0, 8),
        (-3.0, 8),
        (float("inf"), 8),
        (float("nan"), 8),
        (0.1, 1),
    ],
)
def test_local_refusal_retry_boundaries(retry: float | None, expected: int) -> None:
    from core.local_backpressure import local_backpressure_policy

    assert local_backpressure_policy().retry_after_s == 8
    status, headers, body = build_local_backpressure_refusal(
        "slot_lease_timeout", retry
    )
    assert status == 503
    assert dict(headers)["Retry-After"] == str(expected)
    assert json.loads(body)["error"]["retry_after_s"] == expected


@pytest.mark.parametrize("cls", [RouteRefusal, PassthroughRouteRefusal])
def test_canonical_local_refusal_preserves_class(cls: type[RouteRefusal]) -> None:
    from core.backend_adapter import PreSendTransientError
    from core.refusal_policy import canonical_local_refusal

    original = _error()
    error: Any = cls(
        original.status_code, original.response_headers, original.response_body
    )
    error.local_trusted = True
    result = canonical_local_refusal(error)
    assert type(result) is cls
    assert isinstance(result, PreSendTransientError) is False
    assert result is not error
    assert result.status_code == 503
    assert dict(result.response_headers)["Retry-After"] == "7"
    assert dict(result.response_headers)["X-Bridge-Error-Scope"] == "local_backpressure"
    assert json.loads(result.response_body)["error"] == {
        "type": "admission_backpressure",
        "code": "admission_backpressure",
        "message": "local admission capacity unavailable",
        "upstream_code": "admission_overloaded",
        "retry_after_s": 7,
    }
    assert extract_refusal_error_view(result).local_trusted
    assert canonical_local_refusal(result) is result
