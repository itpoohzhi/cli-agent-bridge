from __future__ import annotations

import http.client
import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Semaphore, Thread
from types import SimpleNamespace

import pytest

from core import sq_probe_http, sq_probe_senders
from core.gopro_credentials import GoProCredentials
from core.gopro_limits import load_gopro_limits
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_outcome_classify import classify_http_outcome
from core.sq_policy import DEFAULT_PROBE_DEADLINE_S, validate_policy_config
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_probe_http import MAX_PROBE_BODY_BYTES, ProbeResponseError
from core.sq_probe_senders import ConfiguredHttpProbeSender, resolve_probe_max_tokens
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import SqPaths
from tests.sq_test_support import sq_clock as sq_clock
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config
from tests.sq_test_support import sq_runtimes as sq_runtimes

PAYLOAD: dict[str, object] = {'messages': [{'role': 'user', 'content': 'OK'}]}
SECRET = 'sk-secret-test-123'
_OK_CHOICE: dict[str, object] = {'message': {'content': 'OK'}, 'finish_reason': 'stop'}
PAIR = PairKey('probe-model', 't1')

def _adapter(port: int, mp: pytest.MonkeyPatch | None) -> SimpleNamespace:
    adapter = SimpleNamespace(
        id='t1', kind='passthrough', host=None, max_concurrent=1, config={},
        _host='127.0.0.1', _port=port, _base_path='/v1', _upstream_key='test-key', _slots=Semaphore(1),
        active_count=lambda: 0, get_models=lambda: [SimpleNamespace(id='probe-model')],
        _catalog_source=lambda: {'models': {'probe-model': {'upstream_model': 'target-model'}}},
        _uses_responses_api=lambda: False, _configure_endpoint=lambda: None, _upstream_headers=lambda raw, headers: {},
    )
    if mp is None:
        return adapter
    defaults = json.loads(Path('adapters/gigachat_gopro_defaults.json').read_text(encoding='utf-8'))
    limits = load_gopro_limits({**defaults, 'safety_cap_s': 10.0})
    url = f'https://127.0.0.1:{port}'
    creds = GoProCredentials('test', url, 'test-id', 'test-secret')
    adapter.kind, adapter._gopro_limits, adapter._allow = 'gigachat_gopro_openai', limits, ()
    adapter._base_url, adapter._gopro_slots = url, Semaphore(1)
    adapter.preflight = lambda: SimpleNamespace(ok=True)
    adapter._chat_path = lambda: limits.openai_chat_path
    adapter._build_payload = lambda req, *_a: json.dumps(req).encode()
    class _TLS(http.client.HTTPConnection):
        def __init__(self, host: str, port: int | None = None, timeout: float | None = None, context: object = None) -> None:
            del context
            super().__init__(host, port, timeout=timeout)
    mp.setattr(sq_probe_senders, 'load_gopro_credentials', lambda *_a, **_k: creds)
    mp.setattr(sq_probe_senders, 'resolve_ca_file', lambda *_a, **_k: None)
    mp.setattr(http.client, 'HTTPSConnection', _TLS)
    return adapter

def _assert_slot_released(adapter: SimpleNamespace) -> None:
    assert adapter._slots.acquire(blocking=False) is True
    adapter._slots.release()

@contextmanager
def _serve(status: int, raw: bytes, delay_s: float = 0.0, *, partial: bool = False, two_step: bool = False, gopro: pytest.MonkeyPatch | None = None) -> Iterator[SimpleNamespace]:
    stop = Event()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal two_step
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            if delay_s:
                stop.wait(delay_s)
            code, body = (200, b'{"tok":"t","exp":9999999999}') if two_step else (status, raw)
            two_step = False
            try:
                self.send_response(code)
                self.send_header('Content-Type', 'text/event-stream' if partial else 'application/json')
                self.send_header('Connection', 'close') if partial else self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if partial:
                    self.wfile.flush()
                    stop.wait(1.0)
            except OSError:
                return
        def log_message(self, format: str, *args: object) -> None:
            del format, args
    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        adapter = _adapter(server.server_port, gopro)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            yield adapter
            _assert_slot_released(adapter)
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=1.0)

@pytest.fixture
def quarantined(sq_isolation: SqPaths, sq_publish_config: Callable[..., object], sq_runtimes: list[SlidingQuarantineRuntime], sq_clock: Callable[[], float]) -> SlidingQuarantineRuntime:
    sq_publish_config({'sliding_quarantine': {'enabled': True, 'failure_threshold': 1, 'min_samples': 1, 'quarantine_ttl_s': 0.0, 'probe_interval_s': 1.0}})
    runtime = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0), sq_isolation.quota_cache, sq_isolation.checkpoint)
    sq_runtimes.append(runtime)
    runtime.record_outcome(PAIR, Outcome.FAIL_429, sq_clock())
    rec = runtime.owner.snapshot(PAIR)
    assert rec is not None and rec.state is HealthState.QUARANTINED
    return runtime

def _apply_probe_outcome(runtime: SlidingQuarantineRuntime, at_s: float, outcome: Outcome, status_code: int | None = None) -> HealthState:
    rec = runtime.owner.snapshot(PAIR)
    assert rec is not None
    runtime.owner.acquire_probe(PAIR, at_s, rec.epoch, rec.recovery_generation)
    runtime.owner.apply_probe_result(ProbeResult(PAIR, rec.epoch, outcome, at_s + 0.1, status_code=status_code), rec.recovery_generation)
    updated = runtime.owner.snapshot(PAIR)
    assert updated is not None
    return updated.state

def _g01_body() -> bytes:
    """Строит фикстуру G-01: ровно 564 байта ответа :10830 при max_tokens=1."""
    data: dict[str, object] = {'id': '', 'object': 'chat.completion', 'created': 0, 'model': 'MiniMax-M2.7', 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': ''}, 'finish_reason': 'length'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 1, 'total_tokens': 11}, 'base_resp': {'status_code': 0, 'status_msg': ''}}
    data['id'] = 'a' * (564 - len(json.dumps(data, separators=(',', ':')).encode()))
    raw = json.dumps(data, separators=(',', ':')).encode()
    assert len(raw) == 564
    return raw

def _sized_ok_body(size: int) -> str:
    head, tail = '{"id":"', '","choices":[{"message":{"content":"OK"},"finish_reason":"stop"}]}'
    return head + 'a' * (size - len(head) - len(tail)) + tail

def test_default_probe_deadline_and_env_override(sq_isolation: SqPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    del sq_isolation
    assert DEFAULT_PROBE_DEADLINE_S == 45.0 and validate_policy_config().probe_deadline_s == 45.0
    assert 5.7 < DEFAULT_PROBE_DEADLINE_S and 6.2 < DEFAULT_PROBE_DEADLINE_S
    for deadline in (12.0, 5.0):
        monkeypatch.setenv('BRIDGE_SQ_PROBE_DEADLINE_S', str(deadline))
        assert SlidingQuarantineConfigAdapter(stat_ttl_s=0).current().probe_deadline_s == deadline

def test_slow_complete_probe_succeeds_and_recovers_to_live(quarantined: SlidingQuarantineRuntime, sq_clock: Callable[[], float]) -> None:
    with _serve(200, json.dumps({'choices': [_OK_CHOICE]}).encode(), 0.12) as adapter:
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(ProbeTarget(PAIR, 'passthrough', True, quarantined.epoch_owner.epoch, deadline_s=0.04, cleanup_s=0.02), PAYLOAD, 0.04)
        _assert_slot_released(adapter)
        status_code, _h, body = ConfiguredHttpProbeSender(adapter)(ProbeTarget(PAIR, 'passthrough', True, quarantined.epoch_owner.epoch, deadline_s=0.8, cleanup_s=0.02), PAYLOAD, 0.8)
        assert status_code == 200 and sq_probe_http.completed_probe_response(body) is True
    assert _apply_probe_outcome(quarantined, sq_clock() + 1.0, Outcome.SUCCESS, 200) is HealthState.LIVE

def test_partial_first_chunk_then_stall_is_failure_not_live(quarantined: SlidingQuarantineRuntime, sq_clock: Callable[[], float]) -> None:
    with _serve(200, b'data: partial\n\n', partial=True) as adapter:
        started_at = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(ProbeTarget(PAIR, 'passthrough', True, quarantined.epoch_owner.epoch, deadline_s=0.08, cleanup_s=0.02), PAYLOAD, 0.08)
        assert time.monotonic() - started_at < 0.5
    assert _apply_probe_outcome(quarantined, sq_clock() + 1.0, Outcome.FAIL_TRANSPORT) is HealthState.QUARANTINED

def test_incomplete_http_200_response_keeps_quarantined(quarantined: SlidingQuarantineRuntime, sq_clock: Callable[[], float]) -> None:
    with _serve(200, b'{"choices": []}') as adapter:
        with pytest.raises(OSError, match='probe_incomplete_response'):
            ConfiguredHttpProbeSender(adapter)(ProbeTarget(PAIR, 'passthrough', True, quarantined.epoch_owner.epoch, deadline_s=0.5, cleanup_s=0.02), PAYLOAD, 0.5)
    assert sq_probe_http.completed_probe_response('{"choices": []}') is False
    assert _apply_probe_outcome(quarantined, sq_clock() + 1.0, Outcome.FAIL_TRANSPORT) is HealthState.QUARANTINED

@pytest.mark.parametrize(('kind', 'phase', 'status', 'raw_body'), [('passthrough', 'chat', 401, b'sk-sec-' + b'x' * 128), ('passthrough', 'chat', 403, b'\xff\xfeBearer bad'), ('gigachat_gopro_openai', 'token', 401, b'\xff\xfe' + b'x' * 128), ('gigachat_gopro_openai', 'chat', 403, b'\xff\xfe' + b'x' * 128)])
def test_http_401_403_oversized_and_invalid_utf8_fail_terminal(kind: str, phase: str, status: int, raw_body: bytes, quarantined: SlidingQuarantineRuntime, sq_clock: Callable[[], float], monkeypatch: pytest.MonkeyPatch) -> None:
    before = quarantined.owner.snapshot(PAIR)
    assert before is not None
    gopro = monkeypatch if kind == 'gigachat_gopro_openai' else None
    with _serve(status, raw_body, two_step=gopro is not None and phase == 'chat', gopro=gopro) as adapter:
        code, _h, _b = ConfiguredHttpProbeSender(adapter)(ProbeTarget(PAIR, kind, True, quarantined.epoch_owner.epoch, deadline_s=0.5, cleanup_s=0.02, response_max_bytes=64), PAYLOAD, 0.5)
    outcome = classify_http_outcome(code)
    state = _apply_probe_outcome(quarantined, sq_clock() + 1.0, outcome, code)
    after = quarantined.owner.snapshot(PAIR)
    assert after is not None and (outcome, state, after.quarantine_until_s) == (Outcome.FAIL_TERMINAL, HealthState.QUARANTINED, before.quarantine_until_s)

def test_http_500_oversized_keeps_error() -> None:
    target = ProbeTarget(PAIR, 'passthrough', True, 1, deadline_s=0.5, cleanup_s=0.02, response_max_bytes=32)
    with _serve(500, b'z' * 64) as adapter:
        with pytest.raises(OSError, match='probe_response_too_large'):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)

def test_dispatch_sanitizes_probe_outcome_log_detail(caplog: pytest.LogCaptureFixture) -> None:
    class _Adapter:
        kind = 'other'
        def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
            return ProbeResult(target.pair, target.epoch, Outcome.FAIL_OTHER, now_s, detail='Authorization: Bearer secret\nforged=1')
        __call__ = probe
    dispatcher = ProbeDispatcher()
    dispatcher.register('other', _Adapter())
    with caplog.at_level(logging.INFO, logger='core.sq_probe_dispatch'):
        dispatcher.dispatch(ProbeTarget(PAIR, 'other', True, 1), 10.0)
    msg, reason = caplog.records[-1].getMessage(), str(caplog.records[-1].__dict__.get('reason', ''))
    assert all('Bearer secret' not in value and '\n' not in value for value in (msg, reason))

def test_g01_fixture_564_bytes_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('BRIDGE_SQ_PROBE_MAX_TOKENS', raising=False)
    raw = _g01_body()
    assert sq_probe_http.probe_completion_reason(raw.decode()) is None and sq_probe_http.completed_probe_response(raw.decode()) is True
    with _serve(200, raw) as adapter:
        target = ProbeTarget(PAIR, 'passthrough', True, 1, deadline_s=0.5, cleanup_s=0.02)
        code, _h, body = ConfiguredHttpProbeSender(adapter)(target, {**PAYLOAD, 'max_tokens': 1}, 0.5)
        assert code == 200 and body.encode() == raw and sq_probe_http.completed_probe_response(body) is True

def test_reasoning_details_and_envelope_reasons() -> None:
    n32, n33 = [{}] * 31 + [{'text': 'ok'}], [{}] * 32 + [{'text': 'ok'}]
    empty: dict[str, object] = {'message': {'content': ''}, 'finish_reason': 'length'}
    cases: list[tuple[str, str | None]] = [
        (json.dumps({'choices': [{'message': {'content': '', 'reasoning_details': n32}, 'finish_reason': 'stop'}]}), None),
        (json.dumps({'choices': [{'message': {'content': '', 'reasoning_details': n33}, 'finish_reason': 'stop'}]}), 'no_generation'),
        (json.dumps({'choices': [{'message': {'content': '', 'reasoning_details': [{}] * 33}, 'finish_reason': 'length'}], 'usage': {'completion_tokens': 1}}), None),
        (json.dumps({'error': {'message': SECRET}, 'choices': [_OK_CHOICE]}), 'provider_error'),
        (json.dumps({'base_resp': {'status_code': 1004, 'status_msg': SECRET}, 'choices': [_OK_CHOICE]}), 'provider_error'),
        (json.dumps({'base_resp': {'status_code': True}, 'choices': [_OK_CHOICE]}), 'provider_error'),
        (json.dumps({'base_resp': {'status_code': False}, 'choices': [_OK_CHOICE]}), 'provider_error'),
        (json.dumps({'choices': [_OK_CHOICE], 'usage': {'completion_tokens': 0}}), 'zero_or_invalid_tokens'),
        (json.dumps({'choices': [_OK_CHOICE], 'usage': {'completion_tokens': True}}), 'zero_or_invalid_tokens'),
        (json.dumps({'choices': [_OK_CHOICE], 'usage': {'completion_tokens': False}}), 'zero_or_invalid_tokens'),
        (json.dumps({'choices': [empty], 'usage': {'completion_tokens': 1}}), None),
        (json.dumps({'choices': []}), 'empty_choices'), ('{bad json ' + SECRET, 'malformed'),
    ]
    for body, expected in cases:
        assert sq_probe_http.probe_completion_reason(body) == expected

def test_base_resp_status_code_null_and_absent() -> None:
    null_code = json.dumps({'base_resp': {'status_code': None}, 'choices': [_OK_CHOICE]})
    str_code = json.dumps({'base_resp': {'status_code': '0'}, 'choices': [_OK_CHOICE]})
    no_code = json.dumps({'base_resp': {}, 'choices': [_OK_CHOICE]})
    assert sq_probe_http.probe_completion_reason(null_code) == 'provider_error'
    assert sq_probe_http.completed_probe_response(null_code) is False
    assert sq_probe_http.probe_completion_reason(str_code) == 'provider_error'
    assert sq_probe_http.probe_completion_reason(no_code) is None
    assert sq_probe_http.completed_probe_response(no_code) is True

def test_body_size_boundaries() -> None:
    assert MAX_PROBE_BODY_BYTES == 65536
    for size, expected in ((65535, None), (65536, None), (65537, 'oversize')):
        body = _sized_ok_body(size)
        assert len(body.encode()) == size and sq_probe_http.probe_completion_reason(body) == expected
    target = ProbeTarget(PAIR, 'passthrough', True, 1, deadline_s=0.5, cleanup_s=0.02, response_max_bytes=MAX_PROBE_BODY_BYTES)
    with _serve(200, _sized_ok_body(MAX_PROBE_BODY_BYTES).encode()) as adapter:
        assert ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)[0] == 200
    with _serve(200, _sized_ok_body(MAX_PROBE_BODY_BYTES + 1).encode()) as adapter:
        with pytest.raises(ProbeResponseError) as exc_info:
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)
        assert exc_info.value.reason_code == 'oversize'

@pytest.mark.parametrize(('status', 'raw', 'delay_s', 'exp_outcome', 'exp_reason'), [
    (502, SECRET.encode(), 0.0, None, 'http_error'), (503, SECRET.encode(), 0.0, None, 'http_error'), (500, SECRET.encode(), 0.0, None, 'http_error'),
    (401, b'{"error":"sk-secret-test-123"}', 0.0, Outcome.FAIL_TERMINAL, 'http_error'),
    (200, b'{"choices": []}', 0.0, Outcome.FAIL_TRANSPORT, 'empty_choices'),
    (200, b'{"choices":[{"message":{"content":""},"finish_reason":"stop"}],"usage":{"completion_tokens":0}}', 0.0, Outcome.FAIL_TRANSPORT, 'zero_or_invalid_tokens'),
    (200, b'{bad json sk-secret-test-123', 0.0, Outcome.FAIL_TRANSPORT, 'malformed'),
    (200, b'{"choices":[{"message":{"content":"OK"},"finish_reason":"stop"}]}', 0.5, Outcome.FAIL_TIMEOUT, 'timeout'),
])
def test_negative_http_and_timeout_responses_keep_quarantined(status: int, raw: bytes, delay_s: float, exp_outcome: Outcome | None, exp_reason: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, quarantined: SlidingQuarantineRuntime, sq_clock: Callable[[], float]) -> None:
    monkeypatch.delenv('BRIDGE_SQ_PROBE_MAX_TOKENS', raising=False)
    rec = quarantined.owner.snapshot(PAIR)
    assert rec is not None
    with _serve(status, raw, delay_s) as adapter:
        target = ProbeTarget(PAIR, 'passthrough', True, rec.epoch, deadline_s=0.06 if delay_s else 0.5, cleanup_s=0.02)
        with caplog.at_level(logging.INFO, logger='core.sq_probe_senders'):
            result = sq_probe_http.execute_probe_request(target, sq_clock(), PAYLOAD, ConfiguredHttpProbeSender(adapter))
    assert result.outcome is not Outcome.SUCCESS and SECRET not in caplog.text and SECRET not in result.detail
    assert f'reason_code={exp_reason}' in caplog.text
    if exp_outcome is not None:
        assert result.outcome is exp_outcome
    if delay_s:
        assert result.detail == 'probe_timeout'
    elif status != 200:
        assert result.status_code == status
    else:
        assert result.detail == exp_reason
    quarantined.owner.acquire_probe(PAIR, sq_clock(), rec.epoch, rec.recovery_generation)
    quarantined.owner.apply_probe_result(result, rec.recovery_generation)
    updated = quarantined.owner.snapshot(PAIR)
    assert updated is not None and updated.state is HealthState.QUARANTINED

@pytest.mark.parametrize(('env_val', 'arg', 'expected'), [('', 1, 1), ('', 256, 256), ('1', 999, 1), ('256', 0, 256), ('', 0, None), ('', -1, None), ('', 257, None), ('', True, None), ('0', 1, None), ('257', 1, None), ('1000', 1, None), ('abc', 1, None)])
def test_max_tokens_bounds_and_probe_failure_reason(env_val: str, arg: object, expected: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('BRIDGE_SQ_PROBE_MAX_TOKENS', raising=False)
    if env_val:
        monkeypatch.setenv('BRIDGE_SQ_PROBE_MAX_TOKENS', env_val)
    if expected is None:
        with pytest.raises(ProbeUnavailable, match='probe_max_tokens_invalid'):
            resolve_probe_max_tokens(arg)
    else:
        assert resolve_probe_max_tokens(arg) == expected
    exc_cases: list[tuple[Exception, str]] = [(ProbeResponseError(SECRET, 'malformed'), 'malformed'), (TimeoutError(SECRET), 'timeout'), (ProbeUnavailable(SECRET), 'unavailable'), (OSError(SECRET), 'transport_error'), (RuntimeError(SECRET), 'probe_error')]
    for exc, reason in exc_cases:
        actual = sq_probe_http.probe_failure_reason(exc)
        assert actual == reason and SECRET not in actual
