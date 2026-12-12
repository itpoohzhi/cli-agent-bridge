from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

import core.request_retry_dispatch as dispatch
from core.request_retry_sink import RequestAttemptSink
from core.route_attempts import RouteRefusal
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import RouteSpec


class _Reservation:
    def __init__(self, max_total_attempts: int = 2) -> None:
        self.remaining = 100
        self.granted = 100
        self.borrowed = 0
        self.max_total_attempts = max_total_attempts

    def consume(self, *_args: Any, **_kwargs: Any) -> bool:
        self.remaining -= 1
        return True

    def try_consume(self, *_args: Any, **_kwargs: Any) -> bool:
        return self.consume(*_args, **_kwargs)

    def release(self, *_args: Any, **_kwargs: Any) -> None:
        pass


def _guard() -> Any:
    return SimpleNamespace(
        blocked=False,
        quota_refusal=None,
        route_cb=None,
        key=('test',),
        succeed=lambda *_args: None,
        record_error=lambda *_args: None,
        record_exception=lambda *_args: None,
        release=lambda: None,
    )


class _Handler:
    def __init__(self) -> None:
        self.path = '/v1/chat/completions'
        self.connection = object()
        self._trace = None
        self._exec_plan = None
        self._exec_request = None
        self._request_retry_scope: Any = None
        self.emitted: list[str] = []

    def _emit(self, chunk: str) -> None:
        self.emitted.append(chunk)


class _InnerSink:
    def __init__(self, route: Any) -> None:
        self.route = route

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        scope = self.route.handler._request_retry_scope
        scope.headers_committed = True

    def write(self, chunk: bytes) -> None:
        self.route.handler._emit(chunk.decode('utf-8'))


class _Ports:
    def __init__(self, script: list[BaseException | None], *, keepalive: bool, content: bool, max_attempts: int = 2) -> None:
        self.script = script
        self.keepalive = keepalive
        self.content = content
        self.calls = 0
        self._RUNTIME = object()
        self.reservation = _Reservation(max_attempts)

    def _pin_effort(self, route: Any) -> Any:
        return route

    def _effort(self, _route: Any) -> str:
        return 'high'

    def _credential_scope(self, _route: Any, _spec: Any) -> str:
        return 'test-scope'

    def _begin_retry_request(self, *_args: Any, **_kwargs: Any) -> _Reservation:
        return self.reservation

    def _eligible(self, *_args: Any) -> bool:
        return True

    def _route_failover(self, _route: Any, _backend: str) -> Any:
        return SimpleNamespace(
            quota_group='test',
            quota_failover_opt_in=False,
            matches=lambda _status, _body: True,
        )

    def prepare_post_body(self, _route: Any) -> bytes:
        return b'{}'

    def note_attempt_error(self, *_args: Any) -> None:
        pass

    def flush_terminal(self, _route: Any) -> None:
        pass

    def _attempt(self, route: Any, _spec: Any, _body: Any, _attempt: Any) -> None:
        index = self.calls
        self.calls += 1
        scope = route.handler._request_retry_scope
        sink: Any = None
        if self.keepalive and index == 0:
            inner = _InnerSink(route)
            sink = RequestAttemptSink(inner, scope)
            sink.start(200, [('Content-Type', 'text/event-stream')])
            sink.write(b': keepalive\n\n')
        if self.content:
            scope.content_committed = True
        outcome = self.script[min(index, len(self.script) - 1)]
        if outcome is not None:
            if isinstance(outcome, RouteRefusal) and outcome.response_body.startswith(b'event: error'):
                if sink is None:
                    inner = _InnerSink(route)
                    sink = RequestAttemptSink(inner, scope)
                    sink.start(200, [('Content-Type', 'text/event-stream')])
                sink.write(outcome.response_body)
            else:
                raise outcome


def _make_route() -> Any:
    return SimpleNamespace(
        model_id='test-model',
        model={'backend': 'test-backend-a', 'routing': {}},
        request={},
        handler=_Handler(),
        host=SimpleNamespace(_client_gone=lambda _connection: False),
    )


def _sse_error(message: str, error_type: str, code: str | None = None) -> bytes:
    error: dict[str, str] = {'message': message, 'type': error_type}
    if code is not None:
        error['code'] = code
    payload = json.dumps({'error': error}, ensure_ascii=False, separators=(',', ':'))
    return ('event: error\ndata: ' + payload + '\n\n').encode('utf-8')


def _refusal(body: bytes, status: int = 502) -> RouteRefusal:
    return RouteRefusal(status, (('Content-Type', 'text/event-stream'),), body)


def _error_frame(route: Any) -> str:
    for line in reversed(''.join(route.handler.emitted).splitlines()):
        if line.startswith('data: ') and line[6:] != '[DONE]':
            return line[6:]
    raise AssertionError('SSE error frame not emitted')


def _error_payload(route: Any) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(_error_frame(route))
    return payload['error']


@pytest.fixture
def run_dispatch(monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[Any, _Ports]]:
    monkeypatch.setattr(dispatch, 'get_route_cb', lambda _runtime: None)
    monkeypatch.setattr(dispatch, 'acquire_cb_guard', lambda *_args, **_kwargs: _guard())
    monkeypatch.setattr(dispatch, 'finalize_routes_exit', lambda *_args: None)
    monkeypatch.setattr(dispatch, 'emit_route_failure', lambda *_args: None)
    monkeypatch.setattr(time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(dispatch.RetryPolicy, 'compute_delay', lambda *_args: 0.0)

    def run(
        script: list[BaseException | None],
        *,
        keepalive: bool = True,
        content: bool = False,
        max_attempts: int = 2,
    ) -> tuple[Any, _Ports]:
        monkeypatch.setattr(
            dispatch,
            '_config',
            lambda: replace(RetryBudgetConfig(), max_attempts=max_attempts),
        )
        monkeypatch.setattr(
            dispatch.RequestRetryFlags,
            'read',
            staticmethod(
                lambda: dispatch.RequestRetryFlags(
                    request_retry_orchestrator_enabled=True,
                    request_retry_same_route_enabled=True,
                    request_retry_failover_enabled=True,
                    retry_after_keepalive_headers_enabled=True,
                )
            ),
        )
        route = _make_route()
        ports = _Ports(script, keepalive=keepalive, content=content, max_attempts=max_attempts)
        specs = tuple(
            RouteSpec(name, name, 100, 0, params={})
            for name in ('test-backend-a', 'test-backend-b')
        )
        dispatch.run_request(route, specs, ports=ports)
        return route, ports

    return run


def test_committed_refusal_without_code_retries_and_projects(run_dispatch) -> None:
    refusal = _refusal(_sse_error('Model turn failed', 'upstream_error'))
    route, ports = run_dispatch([refusal, refusal], max_attempts=2)
    assert ports.calls == 2
    assert any(chunk.startswith(': keepalive') for chunk in route.handler.emitted)
    payload = _error_payload(route)
    assert payload['message'] == 'Model turn failed'
    assert payload['type'] == 'upstream_error'
    assert 'route_refused' not in payload


def test_resident_turn_failed_is_retried_as_transport(run_dispatch) -> None:
    refusal = _refusal(_sse_error('Resident turn failed', 'upstream_error', 'resident_turn_failed'))
    route, ports = run_dispatch([refusal, refusal], max_attempts=2)
    assert ports.calls == 2
    payload = _error_payload(route)
    assert payload['message'] == 'Resident turn failed'
    assert payload['code'] == 'resident_turn_failed'


def test_error_type_and_error_code_remain_distinct(run_dispatch) -> None:
    refusal = _refusal(_sse_error('Quota exceeded', 'upstream_api_error', 'quota_exceeded'), 429)
    route, _ = run_dispatch([refusal], max_attempts=1)
    payload = _error_payload(route)
    assert payload['type'] == 'upstream_api_error'
    assert payload['code'] == 'quota_exceeded'


@pytest.mark.parametrize('body', [b'{broken', b'x' * 65537])
def test_malformed_and_oversized_bodies_use_safe_fallback(run_dispatch, body: bytes) -> None:
    route, _ = run_dispatch([_refusal(body)], max_attempts=1)
    assert _error_payload(route).get('code') == 'route_refused'


def test_empty_refusal_projection_has_safe_code() -> None:
    route = _make_route()
    dispatch._emit_committed_stream_error(route, RouteRefusal(502, (), b''))
    assert _error_payload(route).get('code') == 'route_refused'


def test_bearer_and_sk_canaries_are_redacted(run_dispatch) -> None:
    message = 'upstream Bearer secret_canary sk-1234567890abcdef123456'
    refusal = _refusal(_sse_error(message, 'upstream_error'))
    route, _ = run_dispatch([refusal], max_attempts=1)
    wire = ''.join(route.handler.emitted)
    assert 'secret_canary' not in wire
    assert 'sk-1234567890abcdef123456' not in wire


def test_unicode_and_long_message_respect_wire_cap(run_dispatch) -> None:
    message = 'Ошибка: ' + 'ё' * 5000 + '\n' + chr(34) + chr(92)
    refusal = _refusal(_sse_error(message, 'upstream_error'))
    route, _ = run_dispatch([refusal], max_attempts=1)
    frame = _error_frame(route)
    payload = json.loads(frame)['error']
    assert payload['message']
    wire = json.dumps(
        {'error': {'message': payload['message'], 'type': payload['type'], 'code': payload['code']}},
        ensure_ascii=False,
    ).encode('utf-8')
    assert len(wire) <= 4096
    assert json.loads(wire.decode('utf-8'))['error']['message'] == payload['message']


@pytest.mark.parametrize(
    ('status', 'error_type', 'code'),
    [
        (400, 'invalid_request_error', 'context_length_exceeded'),
        (400, 'invalid_request_error', 'content_filter'),
        (401, 'invalid_api_key', 'invalid_api_key'),
    ],
)
def test_non_retryable_client_error_never_retries(run_dispatch, status, error_type, code) -> None:
    refusal = _refusal(_sse_error('Rejected', error_type, code), status)
    route, ports = run_dispatch([refusal, refusal], max_attempts=3)
    assert ports.calls == 1
    payload = _error_payload(route)
    assert payload['type'] == error_type
    assert payload['code'] == code


def test_content_committed_prevents_retry(run_dispatch) -> None:
    refusal = _refusal(_sse_error('Stream failed', 'upstream_error', 'stream_interrupted'))
    route, ports = run_dispatch([refusal, refusal], content=True, max_attempts=3)
    assert ports.calls == 1
    assert _error_payload(route)['message'] == 'Stream failed'
