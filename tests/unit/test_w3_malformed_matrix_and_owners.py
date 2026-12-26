from __future__ import annotations

import pytest

from core.malformed_tool_policy import decide_malformed_tool_action
from core.sse_terminal_contract import EmissionState


from dataclasses import FrozenInstanceError
from pathlib import Path
import hashlib
import sqlite3
from types import SimpleNamespace
from typing import Any

from core import passthrough_facade as facade
from core.malformed_tool_policy import STATE_OWNER_TABLE, build_downstream_retry_headers, extract_retry_context
from core.operation_ledger import OperationState
from core.passthrough_turn_store import ledger_publication_sink, passthrough_headers
from core.request_retry_budget import LedgerRetryReservation, current_ledger_reservation, ledger_attempt_scope, ledger_request_scope
from core.retry_control import RetryReservation
from core.route_attempts import RouteAttempt, RouteRefusal
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import PreSendTransientError, RouteSpec
from core.sse_terminal_contract import CommitState, terminal_record_from_context


@pytest.mark.parametrize(('state', 'retry', 'action'), [
    (EmissionState.NONE, True, 'RETRY_PRE_EMISSION'),
    (EmissionState.REASONING, False, 'TERMINAL_ERROR_AFTER_REASONING'),
    (EmissionState.TOOL_CALL, False, 'TERMINAL_ERROR_POST_EMISSION_NO_RETRY'),
    (EmissionState.CONTENT, False, 'TERMINAL_ERROR_POST_EMISSION_NO_RETRY'),
])
def test_matrix(state: EmissionState, retry: bool, action: str) -> None:
    result = decide_malformed_tool_action(state, True)
    assert (result.should_retry, result.action, result.reason_code) == (retry, action, 'TOOL_PARSE_ERROR')


def test_ok_and_immutable_owners() -> None:
    for state in EmissionState:
        result = decide_malformed_tool_action(state, False)
        assert (result.should_retry, result.action, result.reason_code) == (False, 'OK', None)
    assert len(STATE_OWNER_TABLE) == 4
    entry = STATE_OWNER_TABLE['retry_budget_and_operation_ledger']
    assert entry.single_owner == 'main-bridge'
    assert entry.forbidden_secondary_owners == ('agy-bridge', 'deepseek-harness', 'model-georouter')
    with pytest.raises(TypeError, match='assignment'):
        immutable: Any = STATE_OWNER_TABLE
        immutable['new'] = entry
    with pytest.raises(FrozenInstanceError, match='cannot assign'):
        immutable_entry: Any = entry
        immutable_entry.single_owner = 'nested'


@pytest.mark.parametrize(('value', 'expected'), [('0', 0), ('10', 10), ('11', 10), ('bad', 1), ('-1', 1), ('2.0', 1), ('', 1), ('١', 1)])
def test_case_insensitive_budget(value: str, expected: int) -> None:
    result = extract_retry_context({'x-BRIDGE-OPERATION-id': 'op', 'X-Bridge-Retry-Budget': value,
                                    'x-bridge-request-id': 'req', 'x-bridge-retry-owner': 'main-bridge'}, b'body', True)
    assert result.operation_id == 'op' and result.request_id == 'req'
    assert result.retry_owner == 'main-bridge'
    assert result.options.requested_budget == expected
    assert result.body_sha256 == hashlib.sha256(b'body').hexdigest()
    assert result.options.trusted_caller


def test_hash_and_conflicting_headers_fail_closed() -> None:
    assert extract_retry_context({}, b'').options.requested_budget is None
    assert extract_retry_context({'X-Bridge-Request-Hash': 'wrong'}, b'').options.hash_mismatch
    with pytest.raises(ValueError, match='conflicting'):
        extract_retry_context({'X-Bridge-Retry-Budget': '2', 'x-bridge-retry-budget': '4'}, b'')
    with pytest.raises(ValueError, match='invalid operation'):
        build_downstream_retry_headers('bad\r\nheader', 1)


@pytest.fixture
def enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv('BRIDGE_DYNAMIC_CONFIG_PATH', str(tmp_path / 'dynamic.json'))
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '1')
    path = tmp_path / 'ledger'
    monkeypatch.setenv('BRIDGE_OPERATION_LEDGER_PATH', str(path))
    return path


def make_route(operation: str = 'op', trusted: bool = True) -> Any:
    handler = SimpleNamespace(headers={'x-bridge-operation-id': operation, 'x-bridge-retry-budget': '4'},
                              path='/v1/chat/completions', _transport_attempt=None)
    return SimpleNamespace(handler=handler, model_id='model',
                           ingress=SimpleNamespace(raw=b'body', hub_auth_ok=trusted))


def test_downstream_replaces_case_variants(enabled: Path) -> None:
    route = make_route()
    route.handler.headers.update({'X-Bridge-No-Retry': '0', 'X-Bridge-Retry-Owner': 'nested', 'X-Bridge-Request-Hash': hashlib.sha256(b'body').hexdigest()})
    host = SimpleNamespace(REQUEST_ATTRIBUTION_ENABLED=False)
    call = SimpleNamespace(hub_auth_ok=False)
    with ledger_request_scope(route):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert isinstance(reservation, LedgerRetryReservation)
        with ledger_attempt_scope():
            headers = passthrough_headers(route.handler, host, call)
        lower = {k.lower(): v for k, v in headers.items()}
        assert len(lower) == len(headers)
        assert lower['x-bridge-retry-budget'] == '0'
        assert lower['x-bridge-retry-owner'] == 'main-bridge'
        assert lower['x-bridge-retry-attempt'] == '1'
        assert 'x-bridge-request-hash' not in lower
        assert lower['x-bridge-operation-id'] == 'op'
        assert lower['x-bridge-no-retry'] == '1'
    assert enabled.exists()


def test_legacy_reachable_without_db(enabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('BRIDGE_DURABLE_RETRY_LEDGER', '0')
    monkeypatch.setattr(facade, '_RUNTIME', facade._RuntimeState())
    with ledger_request_scope(make_route()):
        reservation = facade._begin_retry_request(RetryBudgetConfig(max_attempts=10), 10, allow_borrow=True)
        assert type(reservation) is RetryReservation
        assert reservation.max_total_attempts == 3
        assert current_ledger_reservation() is None
    assert not enabled.exists()


def _state(path: Path) -> tuple[str, int]:
    with sqlite3.connect(path) as conn:
        row = conn.execute('SELECT state, attempts FROM operations').fetchone()
    return str(row[0]), int(row[1])


class Sink:
    def __init__(self, path: Path, *, broken: bool = False) -> None:
        self.path = path
        self.broken = broken
        self.data: list[bytes] = []

    def write(self, data: bytes) -> None:
        assert _state(self.path)[0] == 'PUBLISH_INTENT'
        if self.broken:
            raise BrokenPipeError('write failed')
        self.data.append(data)


@pytest.mark.parametrize('broken', [False, True])
def test_write_ahead_before_sink_and_no_replay(enabled: Path, broken: bool) -> None:
    route = make_route()
    with ledger_request_scope(route):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        sink = Sink(enabled, broken=broken)
        try:
            with ledger_attempt_scope():
                ledger_publication_sink(sink).write(b'data: content\n\n')
                if broken:
                    pytest.fail('broken write escaped')
        except BrokenPipeError:
            assert broken
        assert _state(enabled) == ('PUBLISH_INTENT' if broken else 'PUBLISHED', 1)
        assert not reservation.consume()
        with pytest.raises(RouteRefusal):
            with ledger_attempt_scope():
                pytest.fail('committed operation replayed')
    assert sink.data == ([] if broken else [b'data: content\n\n'])


@pytest.mark.parametrize(('operation', 'trusted'), [('', True), ('op', False)])
def test_missing_or_untrusted_identity_cannot_retry(enabled: Path, operation: str, trusted: bool) -> None:
    with ledger_request_scope(make_route(operation, trusted)):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert reservation.max_total_attempts == (2 if (not operation and trusted) else 1)
        with pytest.raises(PreSendTransientError):
            with ledger_attempt_scope():
                raise PreSendTransientError('presend')
        assert not reservation.consume()


def test_transport_gate_uses_ledger_across_four_attempts(enabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    route, calls = make_route(), []
    monkeypatch.setattr(facade, 'selected_route_allowed', lambda _: True)
    monkeypatch.setattr(facade, '_selected', lambda r, spec: (r, None))
    monkeypatch.setattr(facade._pem, 'apply_attempt_effort_map', lambda r, a, body: (r, body))
    def execute(_r: Any, _adapter: Any, _body: Any, _spec: Any) -> None:
        calls.append(_state(enabled)[1])
        raise PreSendTransientError('presend')
    monkeypatch.setattr(facade, '_dispatch_attempt', execute)
    with ledger_request_scope(route):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        for number in range(1, 5):
            with pytest.raises(PreSendTransientError):
                facade._attempt(route, RouteSpec('a', 'a', 100, 0), None, RouteAttempt(1, 1, lambda: 0))
            assert reservation.consume() is (number < 4)
        with pytest.raises(RouteRefusal):
            facade._attempt(route, RouteSpec('b', 'b', 100, 0), None, RouteAttempt(1, 1, lambda: 0))
    assert calls == [1, 2, 3, 4]
    assert _state(enabled) == (OperationState.UNCOMMITTED, 4)


@pytest.mark.parametrize('credential_overlay', [False, True])
def test_disallowed_dispatch_never_admits_or_publishes(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, credential_overlay: bool,
) -> None:
    route = make_route()
    adapter = SimpleNamespace()
    route.host = SimpleNamespace(PassthroughAdapter=SimpleNamespace)
    monkeypatch.setattr(facade, '_selected', lambda r, spec: (r, adapter))
    monkeypatch.setattr(facade._pem, 'apply_attempt_effort_map', lambda r, a, body: (r, body))
    monkeypatch.setattr(facade, 'selected_route_allowed', lambda _: False)
    def upstream(*_args: object) -> None:
        pytest.fail('disallowed route reached upstream')
    def dispatch(selected: Any, body: Any) -> None:
        if facade.selected_route_allowed(selected):
            upstream(selected, body)
    monkeypatch.setattr(facade, '_passthrough', upstream)
    monkeypatch.setattr(facade, 'dispatch_route', dispatch)
    with ledger_request_scope(route):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert isinstance(reservation, LedgerRetryReservation)
        spec = SimpleNamespace(credential_ref='credential' if credential_overlay else None)
        facade._attempt(route, spec, None, RouteAttempt(1, 1, lambda: 0))
        with sqlite3.connect(enabled) as conn:
            assert conn.execute('SELECT state FROM operations').fetchall() == []
        assert reservation.decision.state == OperationState.NEW
        assert not reservation.active and not reservation.published
        assert route.handler._transport_attempt is None


@pytest.mark.parametrize('status', [401, 403, 413, 429])
def test_permanent_failures_cannot_retry(enabled: Path, status: int) -> None:
    with ledger_request_scope(make_route()):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        with pytest.raises(RouteRefusal):
            with ledger_attempt_scope():
                raise RouteRefusal(status)
        # Empty-body 403 stays TERMINAL (fail-closed).
        failover = status == 401
        assert _state(enabled) == ('UNCOMMITTED' if failover else 'TERMINAL', 1)
        if not failover:
            with pytest.raises(RouteRefusal):
                with ledger_attempt_scope():
                    pytest.fail('permanent operation replayed')
        reservation.release_unused()


def test_unknown_terminal_values_use_safe_fallback() -> None:
    record = terminal_record_from_context({'emission_state': 'future', 'commit_state': 'future'}, 'error')
    assert record.emission_state == EmissionState.NONE
    assert record.commit_state == CommitState.UNKNOWN


def test_real_dispatch_owner_caps_transport_and_emits_denial(enabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core import request_retry_dispatch as dispatch
    monkeypatch.setattr(facade, 'selected_route_allowed', lambda _: True)
    import json
    route, calls, wire, telemetry = make_route(), [], [], []
    route.reject = lambda status, code, _msg='': wire.extend([status, code])
    route.request, route.alias_effort, route.model = {}, None, {'backend': 'a'}
    route.handler.connection, route.handler._trace = None, SimpleNamespace(subagent_id=None)
    route.handler._record_telemetry = lambda **data: telemetry.append(data)
    class TerminalSink:
        def start(self, status: int, headers: object) -> None:
            wire.append(status)
        def write(self, data: bytes) -> None:
            wire.append(json.loads(data)['error']['code'])
    route.host = SimpleNamespace(BACKENDS={}, flag_enabled=lambda _: False, _client_gone=lambda _: False,
                                 _HandlerSink=lambda *a, **k: TerminalSink(), _trace_headers=lambda _: [])
    for flag in ('request_retry_orchestrator_enabled', 'request_retry_same_route_enabled', 'retry_replay_gate_fix_enabled'):
        monkeypatch.setenv(flag, '1')
    monkeypatch.setenv('BRIDGE_RETRY_BASE_DELAY_S', '0')
    monkeypatch.setattr(facade, 'effective_model_routing', lambda *a: {})
    monkeypatch.setattr(facade, 'prepare_post_body', lambda _: None)
    monkeypatch.setattr(facade, '_selected', lambda r, spec: (r, None))
    monkeypatch.setattr(facade._pem, 'apply_attempt_effort_map', lambda r, a, body: (r, body))
    def transport(*_args: Any) -> None:
        calls.append(_state(enabled)[1])
        raise PreSendTransientError('presend')
    def execute(r: Any, spec: Any, body: Any, *args: Any) -> None:
        facade._attempt(r, spec, body, RouteAttempt(1, 1, lambda: 0))
    monkeypatch.setattr(facade, '_dispatch_attempt', transport)
    monkeypatch.setattr(dispatch, '_execute', execute)
    facade._dispatch(route)
    assert calls == [1, 2, 3, 4]
    assert wire == [503, 'route_unavailable']
    assert telemetry == [{'status_code': 503, 'error_type': 'route_unavailable'}]
    facade._dispatch(route)
    assert calls == [1, 2, 3, 4]
    assert wire[-2:] == [409, 'RETRY_BUDGET_EXHAUSTED']
    assert len(telemetry) == 2
    assert current_ledger_reservation() is None


@pytest.mark.parametrize('transient_failure', [False, True])
@pytest.mark.parametrize('downstream_headers', [False, True])
def test_real_dispatch_zero_budget_runs_single_primary_attempt_no_retries(
    enabled: Path, monkeypatch: pytest.MonkeyPatch, transient_failure: bool, downstream_headers: bool,
) -> None:
    import json
    from core import request_retry_dispatch as dispatch

    route, calls, wire, telemetry = make_route(), [], [], []
    route.handler.headers = (build_downstream_retry_headers('op', 1) if downstream_headers else
                             {'X-Bridge-Operation-Id': 'op', 'X-Bridge-Retry-Budget': '0'})
    route.reject = lambda status, code, _msg='': wire.extend([status, code])
    route.request, route.alias_effort, route.model = {}, None, {'backend': 'a'}
    route.handler.connection, route.handler._trace = None, SimpleNamespace(subagent_id=None)
    route.handler._record_telemetry = lambda **data: telemetry.append(data)
    class TerminalSink:
        def start(self, status: int, headers: object) -> None:
            wire.append(status)
        def write(self, data: bytes) -> None:
            wire.append(json.loads(data)['error']['code'])
    route.host = SimpleNamespace(BACKENDS={}, flag_enabled=lambda _: False, _client_gone=lambda _: False,
                                 _HandlerSink=lambda *a, **k: TerminalSink(), _trace_headers=lambda _: [])
    for flag in ('request_retry_orchestrator_enabled', 'request_retry_same_route_enabled', 'retry_replay_gate_fix_enabled'):
        monkeypatch.setenv(flag, '1')
    monkeypatch.setenv('BRIDGE_RETRY_BASE_DELAY_S', '0')
    monkeypatch.setattr(facade, 'selected_route_allowed', lambda _: True)
    monkeypatch.setattr(facade, 'effective_model_routing', lambda *a: {})
    monkeypatch.setattr(facade, 'prepare_post_body', lambda _: None)
    monkeypatch.setattr(facade, '_selected', lambda r, spec: (r, None))
    monkeypatch.setattr(facade._pem, 'apply_attempt_effort_map', lambda r, a, body: (r, body))
    def transport(*_args: Any) -> None:
        calls.append(_state(enabled)[1])
        reservation = current_ledger_reservation()
        assert isinstance(reservation, LedgerRetryReservation)
        assert reservation.max_total_attempts == 1 and reservation.reserved == 0
        assert not reservation.consume()
        if transient_failure:
            raise PreSendTransientError('presend')
    def execute(r: Any, spec: Any, body: Any, *args: Any) -> None:
        facade._attempt(r, spec, body, RouteAttempt(1, 1, lambda: 0))
    monkeypatch.setattr(facade, '_dispatch_attempt', transport)
    monkeypatch.setattr(dispatch, '_execute', execute)
    facade._dispatch(route)
    assert calls == [1]
    assert 409 not in wire
    if transient_failure:
        assert wire == [503, 'route_unavailable']
        assert telemetry == [{'status_code': 503, 'error_type': 'route_unavailable'}]
        assert _state(enabled) == (OperationState.UNCOMMITTED, 1)
    else:
        assert wire == []
        assert telemetry == []
        assert _state(enabled) == (OperationState.PUBLISHED, 1)
    assert current_ledger_reservation() is None


def test_failed_publish_intent_never_writes(enabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with ledger_request_scope(make_route()):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert isinstance(reservation, LedgerRetryReservation)
        def unavailable() -> sqlite3.Connection:
            raise sqlite3.OperationalError('disk failed')
        monkeypatch.setattr(reservation.ledger, '_connect', unavailable)
        sink = Sink(enabled)
        with pytest.raises(RouteRefusal):
            with ledger_attempt_scope():
                ledger_publication_sink(sink).write(b'content')
        assert sink.data == []
        assert not reservation.consume()


def test_raw_headers_and_owner_validation() -> None:
    """W3 #4: preserve bridge duplicates while allowing ordinary HTTP repeats."""
    with pytest.raises(ValueError, match='conflicting'):
        extract_retry_context([('X-Bridge-Retry-Budget', '2'), ('X-Bridge-Retry-Budget', '3')], b'')
    result = extract_retry_context(iter([('Via', 'a'), ('via', 'b'), ('Cookie', 'a'), ('cookie', 'b')]), b'')
    assert result.options.requested_budget is None
    with pytest.raises(ValueError, match='owner'):
        build_downstream_retry_headers('op', 1, 'bad\r\nowner')


def test_overlapping_requests_share_owner_and_publish(enabled: Path) -> None:
    """W3 #1/#3: a second request cannot invalidate the first before its first byte."""
    from concurrent.futures import ThreadPoolExecutor
    def other_request() -> None:
        with ledger_request_scope(make_route('other')):
            with ledger_attempt_scope():
                pass
    with ledger_request_scope(make_route()):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert isinstance(reservation, LedgerRetryReservation)
        with ledger_attempt_scope():
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(other_request).result(timeout=10)
            reservation.before_publish()
            reservation.after_publish()
    with sqlite3.connect(enabled) as conn:
        assert conn.execute("SELECT state FROM operations WHERE operation_id='op'").fetchone()[0] == 'PUBLISHED'


def test_unused_reservation_and_once_only_publication(enabled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W3 #3: admission without execution leaves no IN_FLIGHT; chunks persist once."""
    with ledger_request_scope(make_route()):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        reservation.release_unused()
    with sqlite3.connect(enabled) as conn:
        assert conn.execute("SELECT count(*) FROM operations WHERE state='IN_FLIGHT'").fetchone()[0] == 0
    with ledger_request_scope(make_route('published')):
        reservation = facade._begin_retry_request(RetryBudgetConfig(), 4)
        assert isinstance(reservation, LedgerRetryReservation)
        original = reservation.ledger.mark_published
        calls: list[str] = []
        def mark(operation: str, route: str) -> bool:
            calls.append(operation)
            return original(operation, route)
        monkeypatch.setattr(reservation.ledger, 'mark_published', mark)
        with ledger_attempt_scope():
            reservation.before_publish()
            for _ in range(10):
                reservation.after_publish()
        assert calls == ['published']


@pytest.mark.parametrize('quota', [False, True])
def test_all_routes_blocked_leave_no_attempt(enabled: Path, monkeypatch: pytest.MonkeyPatch, quota: bool) -> None:
    """W3 #3: the real route loop finalizes CB/quota exits without spending an attempt."""
    from core import request_retry_dispatch as dispatch
    route = make_route()
    route.request, route.alias_effort = {}, None
    route.model = {'backend': 'a', 'routing': {'catalog_hash': 'test'}}
    route.handler.connection, route.handler._trace = None, SimpleNamespace(subagent_id=None)
    route.host = SimpleNamespace(BACKENDS={}, _client_gone=lambda _: False)
    monkeypatch.setenv('request_retry_orchestrator_enabled', '1')
    monkeypatch.setattr(facade, 'prepare_post_body', lambda _: None)
    monkeypatch.setattr(facade, '_eligible', lambda *args: True)
    monkeypatch.setattr(dispatch, 'get_route_cb', lambda _: (None, None))
    guard = SimpleNamespace(blocked=True, route_cb=None, quota_refusal=RouteRefusal(429) if quota else None)
    monkeypatch.setattr(dispatch, 'acquire_cb_guard', lambda *args: guard)
    wire: list[int] = []
    monkeypatch.setattr(dispatch, 'emit_route_failure', lambda r, err, *args: wire.append(err.status_code))
    def unexpected(*args: object) -> None:
        pytest.fail('blocked route reached upstream')
    monkeypatch.setattr(facade, '_attempt', unexpected)
    facade._run_routes(route, (RouteSpec('a', 'a', 100, 0),), 'seed', None)
    assert wire == [429 if quota else 503]
    with sqlite3.connect(enabled) as conn:
        assert conn.execute('SELECT count(*) FROM operations').fetchone()[0] == 0
    assert current_ledger_reservation() is None


def test_ingress_preserves_same_case_duplicates(enabled: Path) -> None:
    """W3 #4: HTTPMessage pairs reach validation before a mapping can collapse them."""
    from email.message import Message
    route = make_route()
    headers = Message()
    headers['X-Bridge-Retry-Budget'] = '2'
    headers['X-Bridge-Retry-Budget'] = '4'
    route.handler.headers = headers
    with pytest.raises(RouteRefusal):
        with ledger_request_scope(route):
            pytest.fail('conflicting ingress headers admitted')
    assert not enabled.exists()


@pytest.mark.parametrize('code', ['OPERATION_ALREADY_COMMITTED', 'OPERATION_IN_FLIGHT', 'RETRY_LEDGER_UNAVAILABLE'])
def test_ledger_terminal_reason_is_preserved(code: str) -> None:
    """W3 #5: terminal sinks preserve each durable-ledger refusal reason."""
    from core.sse_terminal_contract import terminal_reason_for_error
    assert terminal_reason_for_error(code) == code
