from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Semaphore, Thread
from types import SimpleNamespace

import pytest

from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_policy import DEFAULT_PROBE_DEADLINE_S, validate_policy_config
from core.sq_probe_contract import ProbeTarget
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

PAYLOAD: dict[str, object] = {"messages": [{"role": "user", "content": "OK"}]}


class _FakeAdapter:
    def __init__(self, port: int) -> None:
        self.id = "t1"
        self.kind = "passthrough"
        self.config: dict[str, object] = {}
        self.host = None
        self.max_concurrent = 1
        self._host = "127.0.0.1"
        self._port = port
        self._base_path = "/v1"
        self._upstream_key = "test-key"
        self._slots = Semaphore(1)

    def active_count(self) -> int:
        return 0

    def get_models(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(id="probe-model")]

    def _catalog_source(self) -> dict[str, object]:
        return {"models": {"probe-model": {"upstream_model": "target-model"}}}

    def _uses_responses_api(self) -> bool:
        return False

    def _configure_endpoint(self) -> None:
        return None

    def _upstream_headers(self, raw: bytes, headers: dict[str, str]) -> dict[str, str]:
        del raw, headers
        return {}


@contextmanager
def _serve(
    handler: type[BaseHTTPRequestHandler], stop_event: threading.Event
) -> Iterator[HTTPServer]:
    server = HTTPServer(("127.0.0.1", 0), handler)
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


def _quarantined_runtime(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> tuple[SlidingQuarantineRuntime, PairKey]:
    sq_publish_config(
        {
            "sliding_quarantine": {
                "enabled": True,
                "failure_threshold": 1,
                "min_samples": 1,
                "quarantine_ttl_s": 0.0,
                "probe_interval_s": 1.0,
            }
        }
    )
    runtime = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    sq_runtimes.append(runtime)
    pair = PairKey("probe-model", "t1")
    runtime.record_outcome(pair, Outcome.FAIL_429, sq_clock())
    rec = runtime.owner.snapshot(pair)
    assert rec is not None and rec.state is HealthState.QUARANTINED
    return runtime, pair


def test_default_probe_deadline_and_env_override(
    sq_isolation: SqPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    del sq_isolation

    assert DEFAULT_PROBE_DEADLINE_S == 45.0
    assert validate_policy_config().probe_deadline_s == 45.0
    assert 5.7 < DEFAULT_PROBE_DEADLINE_S and 6.2 < DEFAULT_PROBE_DEADLINE_S

    monkeypatch.setenv("BRIDGE_SQ_PROBE_DEADLINE_S", "12.0")
    assert (
        SlidingQuarantineConfigAdapter(stat_ttl_s=0).current().probe_deadline_s
        == 12.0
    )

    monkeypatch.setenv("BRIDGE_SQ_PROBE_DEADLINE_S", "5.0")
    assert (
        SlidingQuarantineConfigAdapter(stat_ttl_s=0).current().probe_deadline_s
        == 5.0
    )


def test_slow_complete_probe_succeeds_and_recovers_to_live(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(
        sq_isolation, sq_publish_config, sq_runtimes, sq_clock
    )
    stop_event = threading.Event()
    response_body = json.dumps(
        {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length:
                self.rfile.read(content_length)
            stop_event.wait(0.12)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)
            except OSError:
                return

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(
            pair,
            "passthrough",
            True,
            runtime.epoch_owner.epoch,
            deadline_s=0.04,
            cleanup_s=0.02,
        )
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.04)
        _assert_slot_released(adapter)

        target = ProbeTarget(
            pair,
            "passthrough",
            True,
            runtime.epoch_owner.epoch,
            deadline_s=0.8,
            cleanup_s=0.02,
        )
        status_code, _headers, body = ConfiguredHttpProbeSender(adapter)(
            target, PAYLOAD, 0.8
        )
        assert status_code == 200
        assert completed_probe_response(body) is True
        _assert_slot_released(adapter)

    rec = runtime.owner.snapshot(pair)
    assert rec is not None
    runtime.owner.acquire_probe(
        pair, sq_clock() + 1.0, rec.epoch, rec.recovery_generation
    )
    runtime.owner.apply_probe_result(
        ProbeResult(
            pair,
            rec.epoch,
            Outcome.SUCCESS,
            sq_clock() + 1.1,
            status_code=200,
        ),
        rec.recovery_generation,
    )
    rec = runtime.owner.snapshot(pair)
    assert rec is not None and rec.state is HealthState.LIVE


def test_partial_first_chunk_then_stall_is_failure_not_live(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(
        sq_isolation, sq_publish_config, sq_runtimes, sq_clock
    )
    stop_event = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length:
                self.rfile.read(content_length)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b"data: partial\n\n")
                self.wfile.flush()
            except OSError:
                return
            stop_event.wait(1.0)

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(
            pair,
            "passthrough",
            True,
            runtime.epoch_owner.epoch,
            deadline_s=0.08,
            cleanup_s=0.02,
        )
        started_at = time.monotonic()
        with pytest.raises((TimeoutError, OSError)):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.08)
        assert time.monotonic() - started_at < 0.5
        _assert_slot_released(adapter)

    rec = runtime.owner.snapshot(pair)
    assert rec is not None
    runtime.owner.acquire_probe(
        pair, sq_clock() + 1.0, rec.epoch, rec.recovery_generation
    )
    runtime.owner.apply_probe_result(
        ProbeResult(pair, rec.epoch, Outcome.FAIL_TRANSPORT, sq_clock() + 1.1),
        rec.recovery_generation,
    )
    rec = runtime.owner.snapshot(pair)
    assert rec is not None and rec.state is HealthState.QUARANTINED


def test_incomplete_http_200_response_keeps_quarantined(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[..., object],
    sq_runtimes: list[SlidingQuarantineRuntime],
    sq_clock: Callable[[], float],
) -> None:
    runtime, pair = _quarantined_runtime(
        sq_isolation, sq_publish_config, sq_runtimes, sq_clock
    )
    stop_event = threading.Event()
    response_body = b'{"choices": []}'

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length:
                self.rfile.read(content_length)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)
            except OSError:
                return

    with _serve(Handler, stop_event) as server:
        adapter = _FakeAdapter(server.server_port)
        target = ProbeTarget(
            pair,
            "passthrough",
            True,
            runtime.epoch_owner.epoch,
            deadline_s=0.5,
            cleanup_s=0.02,
        )
        with pytest.raises(OSError, match="probe_incomplete_response"):
            ConfiguredHttpProbeSender(adapter)(target, PAYLOAD, 0.5)
        _assert_slot_released(adapter)

    assert completed_probe_response('{"choices": []}') is False

    rec = runtime.owner.snapshot(pair)
    assert rec is not None
    runtime.owner.acquire_probe(
        pair, sq_clock() + 1.0, rec.epoch, rec.recovery_generation
    )
    runtime.owner.apply_probe_result(
        ProbeResult(pair, rec.epoch, Outcome.FAIL_TRANSPORT, sq_clock() + 1.1),
        rec.recovery_generation,
    )
    rec = runtime.owner.snapshot(pair)
    assert rec is not None and rec.state is HealthState.QUARANTINED
