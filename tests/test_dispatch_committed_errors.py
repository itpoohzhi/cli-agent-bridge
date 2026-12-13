from __future__ import annotations

import json

import pytest

import core.request_retry_dispatch as dispatch
from core.route_attempts import RouteRefusal
from tests.test_retry_refusal_projection import (
    _error_payload,
    _make_route,
    run_dispatch as run_dispatch,
)


@pytest.mark.parametrize(
    ('error', 'message'),
    [
        (dispatch.PreSendTransientError('upstream reset secret=sk-1234567890abcdef'), 'upstream reset'),
        (dispatch.AdapterPreSendError('socket closed'), 'socket closed'),
    ],
)
def test_committed_presend_preserves_original_error(run_dispatch, error, message) -> None:
    route, ports = run_dispatch([error], max_attempts=1)
    payload = _error_payload(route)
    assert ports.calls == 1
    assert message in payload['message']
    assert 'sk-1234567890abcdef' not in payload['message']
    assert payload['code'] == 'presend'
    assert payload['type'] == 'stream_error'
    assert 'route_refused' not in json.dumps(payload)


def test_uncommitted_presend_passes_original_exception(run_dispatch, monkeypatch) -> None:
    captured = []
    monkeypatch.setattr(dispatch, 'emit_route_failure', lambda *args: captured.append(args[1]))
    error = dispatch.PreSendTransientError('original connection reset')
    run_dispatch([error], keepalive=False, max_attempts=1)
    assert captured == [error]


def test_committed_retry_failure_retains_payload() -> None:
    from core.request_retry_orchestrator import RetryFailure

    # RetryFailure is a RouteRefusal subclass; its wire payload carries the message.
    error = RetryFailure('empty_result')
    error.response_body = json.dumps({'error': {
        'message': 'unique retry outcome', 'code': 'empty_result', 'type': 'stream_error', 'param': None,
    }}).encode()
    route = _make_route()
    dispatch._emit_committed_stream_error(route, error)
    assert _error_payload(route) == {
        'message': 'unique retry outcome', 'code': 'empty_result', 'type': 'stream_error', 'param': None,
    }


@pytest.mark.parametrize('stream_refusal', [False, True])
def test_committed_refusal_preserves_wire_fields(stream_refusal) -> None:
    from core.refusal_policy import UpstreamStreamRefusal

    cls = UpstreamStreamRefusal if stream_refusal else RouteRefusal
    error = cls(502, (), json.dumps({'error': {
        'message': 'precise upstream message', 'code': 'upstream_unavailable', 'type': 'upstream_error', 'param': None,
    }}).encode())
    route = _make_route()
    dispatch._emit_committed_stream_error(route, error)
    assert _error_payload(route) == {
        'message': 'precise upstream message', 'code': 'upstream_unavailable', 'type': 'upstream_error', 'param': None,
    }


@pytest.mark.parametrize('message', ['', 'я' * 5000])
def test_committed_generic_exception_message_is_bounded(message) -> None:
    from core.refusal_error_view import MAX_REFUSAL_ERROR_WIRE_BYTES

    route = _make_route()
    dispatch._emit_committed_stream_error(route, RuntimeError(message))
    payload = _error_payload(route)
    assert payload['code'] == 'presend'
    assert payload['type'] == 'stream_error'
    assert payload['message'] == (message.encode()[:MAX_REFUSAL_ERROR_WIRE_BYTES].decode() or 'presend')
