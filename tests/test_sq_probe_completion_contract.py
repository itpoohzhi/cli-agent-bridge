from __future__ import annotations

import http.client
import importlib
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Semaphore, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from core.gopro_credentials import GoProCredentials
from core.gopro_limits import load_gopro_limits
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_outcome_classify import classify_http_outcome
from core.sq_policy import DEFAULT_PROBE_DEADLINE_S, validate_policy_config
from core.sq_probe_contract import ProbeTarget
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_probe_http import completed_probe_response
from core.sq_probe_senders import ConfiguredHttpProbeSender
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import (
    SqPaths,
    sq_clock as sq_clock,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

PAYLOAD: dict[str, object] = {'messages': [{'role': 'user', 'content': 'OK'}]}

class _FakeAdapter:
    def __init__(self, port: int) -> None:
        self.id, self.kind, self.host, self.max_concurrent = 't1', 'passthrough', None, 1
        self.config: dict[str, object] = {}
        self._host, self._port, self._base_path, self._upstream_key = '127.0.0.1', port, '/v1', 'test-key'
        self._slots = Semaphore(1)
    def active_count(self) -> int:
        return 0
    def get_models(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(id='probe-model')]
    def _catalog_source(self) -> dict[str, object]:
        return {'models': {'probe-model': {'upstream_model': 'target-model'}}}
    def _uses_responses_api(self) -> bool:
        return False
    def _configure_endpoint(self) -> None:
        return None
    def _upstream_headers(self, raw: bytes, headers: dict[str, str]) -> dict[str, str]:
        del raw, headers
        return {}

@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler], stop_event: threading.Event) -> Iterator[HTTPServer]:
    server = HTTPServer(('127.0.0.1', 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        stop_event.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1.0)

def _assert_slot_released(adapter: _FakeAdapter) -> None:
    acquired = adapter._slots.acquire(blocking=False)
    assert acquired is True
    adapter._slots.release()

def _quarantined_runtime(sq_isolation: SqPaths, sq_publish_config: Callable[..., object], sq_runtimes: list[SlidingQuarantineRuntime], sq_clock: Callable[[], float]) -> tuple[SlidingQuarantineRuntime, PairKey]:
    sq_publish_config({'sliding_quarantine': {'enabled': True, 'failure_threshold': 1, 'min_samples': 1, 'quarantine_ttl_s': 0.0, 'probe_interval_s': 1.0}})
    runtime = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0), sq_isolation.quota_cache, sq_isolation.checkpoint)
    sq_runtimes.append(runtime)
    pair = PairKey('probe-model', 't1')
    runtime.record_outcome(pair, Outcome.FAIL_429, sq_clock())
    rec = runtime.owner.snapshot(pair)
    assert rec is not None and rec.state is HealthState.QUARANTINED
    return runtime, pair

def _apply_probe_outcome(runtime: SlidingQuarantineRuntime, pair: PairKey, at_s: float, outcome: Outcome, status_code: int | None = None) -> HealthState:
    rec = runtime.owner.snapshot(pair)
    assert rec is not None
    runtime.owner.acquire_probe(pair, at_s, rec.epoch, rec.recovery_generation)
    runtime.owner.apply_probe_result(ProbeResult(pair, rec.epoch, outcome, at_s + 0.1, status_code=status_code), rec.recovery_generation)
    updated = runtime.owner.snapshot(pair)
    assert updated is not None
    return updated.state

def test_default_probe_deadline_and_env_override(sq_isolation: SqPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    del sq_isolation
    assert DEFAULT_PROBE_DEADLINE_S == 45.0
    assert validate_policy_config().probe_deadline_s == 45.0
    assert 5.7 < DEFAULT_PROBE_DEADLINE_S and 6.2 < DEFAULT_PROBE_DEADLINE_S
    monkeypatch.setenv('BRIDGE_SQ_PROBE_DEADLINE_S', '12.0')
    assert SlidingQuarantineConfigAdapter(stat_ttl_s=0).current().probe_deadline_s == 12.0
    monkeypatch.setenv('BRIDGE_SQ_PROBE_DEADLINE_S', '5.0')
    assert SlidingQuarantineConfigAdapter(stat_ttl_s=0).current().probe_deadline_s == 5.0

def test_slow_complete_probe_succeeds_and_recovers_to_live(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(sq_isolation, sq_publish_config, sq_runtimes, sq_clock)
    stop_event = threading.Event()
    response_body = json.dumps({'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}]}).encode('utf-8')

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get('Content-Length', '0'))
            if content_length:
                self.rfile.read(content_length)
            stop_event.wait(0.12)
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)
            except OSError:
                return

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(pair, 'passthrough', True, runtime.epoch_owner.epoch, deadline_s=0.04, cleanup_s=0.02)
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.04)
        _assert_slot_released(adapter)
        target = ProbeTarget(pair, 'passthrough', True, runtime.epoch_owner.epoch, deadline_s=0.8, cleanup_s=0.02)
        status_code, _headers, body = ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.8)
        assert status_code == 200
        assert completed_probe_response(body) is True
        _assert_slot_released(adapter)

    assert _apply_probe_outcome(runtime, pair, sq_clock() + 1.0, Outcome.SUCCESS, status_code=200) is HealthState.LIVE

def test_partial_first_chunk_then_stall_is_failure_not_live(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(sq_isolation, sq_publish_config, sq_runtimes, sq_clock)
    stop_event = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get('Content-Length', '0'))
            if content_length:
                self.rfile.read(content_length)
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(b'data: partial\n\n')
                self.wfile.flush()
            except OSError:
                return
            stop_event.wait(1.0)

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(pair, 'passthrough', True, runtime.epoch_owner.epoch, deadline_s=0.08, cleanup_s=0.02)
        started_at = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.08)
        assert time.monotonic() - started_at < 0.5
        _assert_slot_released(adapter)

    assert _apply_probe_outcome(runtime, pair, sq_clock() + 1.0, Outcome.FAIL_TRANSPORT) is HealthState.QUARANTINED

def test_incomplete_http_200_response_keeps_quarantined(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(sq_isolation, sq_publish_config, sq_runtimes, sq_clock)
    stop_event = threading.Event()
    response_body = b'{"choices": []}'

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get('Content-Length', '0'))
            if content_length:
                self.rfile.read(content_length)
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)
            except OSError:
                return

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(pair, 'passthrough', True, runtime.epoch_owner.epoch, deadline_s=0.5, cleanup_s=0.02)
        with pytest.raises(OSError, match='probe_incomplete_response'):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)
        _assert_slot_released(adapter)

    assert completed_probe_response('{"choices": []}') is False
    assert _apply_probe_outcome(runtime, pair, sq_clock() + 1.0, Outcome.FAIL_TRANSPORT) is HealthState.QUARANTINED

def _raw_handler(status: int, raw_body: bytes, two_step: bool) -> type[BaseHTTPRequestHandler]:
    calls = [0]
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            code, body = (200, b'{"tok":"t","exp":9999999999}') if two_step and calls[0] == 0 else (status, raw_body)
            calls[0] += 1
            self.send_response(code)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    return Handler

def _setup_gopro(port: int, mp: pytest.MonkeyPatch) -> _FakeAdapter:
    adapter = _FakeAdapter(port)
    adapter_any: Any = adapter
    senders = importlib.import_module('core.sq_probe_senders')
    defaults = json.loads(Path('adapters/gigachat_gopro_defaults.json').read_text(encoding='utf-8'))
    limits = load_gopro_limits({**defaults, 'safety_cap_s': 10.0})
    url = f'https://127.0.0.1:{port}'
    creds = GoProCredentials('test', url, 'test-id', 'test-secret')
    adapter.kind = 'gigachat_gopro_openai'
    adapter_any._gopro_limits, adapter_any._allow = limits, ()
    adapter_any._base_url, adapter_any._gopro_slots = url, Semaphore(1)
    adapter_any.preflight = lambda: SimpleNamespace(ok=True)
    adapter_any._chat_path = lambda: limits.openai_chat_path
    adapter_any._build_payload = lambda req, *_a: json.dumps(req).encode()
    class _TLS(http.client.HTTPConnection):
        def __init__(self, host: str, port: int | None = None, timeout: float | None = None, context: object = None) -> None:
            del context
            super().__init__(host, port, timeout=timeout)
    mp.setattr(senders, 'load_gopro_credentials', lambda *_a, **_k: creds)
    mp.setattr(senders, 'resolve_ca_file', lambda *_a, **_k: None)
    mp.setattr(http.client, 'HTTPSConnection', _TLS)
    return adapter

@pytest.mark.parametrize(('kind', 'phase', 'status', 'raw_body'), [('passthrough', 'chat', 401, b'sk-sec-' + b'x' * 128), ('passthrough', 'chat', 403, b'\xff\xfeBearer bad'), ('gigachat_gopro_openai', 'token', 401, b'\xff\xfe' + b'x' * 128), ('gigachat_gopro_openai', 'chat', 403, b'\xff\xfe' + b'x' * 128)])
def test_http_401_403_oversized_and_invalid_utf8_fail_terminal(kind: str, phase: str, status: int, raw_body: bytes, request: pytest.FixtureRequest) -> None:
    clk, mp = request.getfixturevalue('sq_clock'), request.getfixturevalue('monkeypatch')
    rt, pair = _quarantined_runtime(request.getfixturevalue('sq_isolation'), request.getfixturevalue('sq_publish_config'), request.getfixturevalue('sq_runtimes'), clk)
    before = rt.owner.snapshot(pair)
    assert before is not None
    two_step = (kind, phase) == ('gigachat_gopro_openai', 'chat')
    with _serve(_raw_handler(status, raw_body, two_step), threading.Event()) as srv:
        adapter = _setup_gopro(srv.server_port, mp) if kind == 'gigachat_gopro_openai' else _FakeAdapter(srv.server_port)
        target = ProbeTarget(pair, kind, True, rt.epoch_owner.epoch, deadline_s=0.5, cleanup_s=0.02, response_max_bytes=64)
        code, _h, _b = ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)
        _assert_slot_released(adapter)
    outcome = classify_http_outcome(code)
    state, after = _apply_probe_outcome(rt, pair, clk() + 1.0, outcome, status_code=code), rt.owner.snapshot(pair)
    assert after is not None
    assert (outcome, state, after.quarantine_until_s) == (Outcome.FAIL_TERMINAL, HealthState.QUARANTINED, before.quarantine_until_s)

def test_http_500_oversized_keeps_error() -> None:
    target = ProbeTarget(PairKey('probe-model', 't1'), 'passthrough', True, 1, deadline_s=0.5, cleanup_s=0.02, response_max_bytes=32)
    with _serve(_raw_handler(500, b'z' * 64, False), threading.Event()) as srv500:
        a500 = _FakeAdapter(srv500.server_port)
        with pytest.raises(OSError, match='probe_response_too_large'):
            ConfiguredHttpProbeSender(a500)(target, PAYLOAD, 0.5)
        _assert_slot_released(a500)

def test_dispatch_sanitizes_probe_outcome_log_detail(caplog: pytest.LogCaptureFixture) -> None:
    class _Adapter:
        kind = 'other'
        def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
            return ProbeResult(target.pair, target.epoch, Outcome.FAIL_OTHER, now_s, detail='Authorization: Bearer secret\nforged=1')
        __call__ = probe
    dispatcher = ProbeDispatcher()
    dispatcher.register('other', _Adapter())
    with caplog.at_level(logging.INFO, logger='core.sq_probe_dispatch'):
        dispatcher.dispatch(ProbeTarget(PairKey('probe-model', 't1'), 'other', True, 1), 10.0)
    msg, reason = caplog.records[-1].getMessage(), str(caplog.records[-1].__dict__.get('reason', ''))
    assert ('Bearer secret' not in msg, '\n' not in msg, 'Bearer secret' not in reason, '\n' not in reason) == (True, True, True, True)
