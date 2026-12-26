"""HTTP-граница при сбоях SQ: настоящие Server/Handler/handle_post поверх `socket.socketpair`."""

from __future__ import annotations

import contextlib
import importlib
import json
import socket
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sq_test_support import SqPaths, sq_isolation as sq_isolation

from adapters.passthrough_adapter import PassthroughAdapter
from core import passthrough_facade, sq_composition
from core.model_penalty import ModelPenaltyTracker
from core.route_attempts import RouteRefusal
from core.route_cb import RouteCB
from core.routing_contract import routes_catalog_hash
from core.sq_checkpoint import CheckpointEnvelope, HealthCheckpointStore
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_file_lock import file_lock
from core.sq_types import ConfigSnapshot, Outcome, PairKey

MODEL = "sq-boundary-model"
BACKENDS = ("sq-a", "sq-b")
PAIR_A, PAIR_B, PAIR_BRIDGE = (PairKey(MODEL, name) for name in (*BACKENDS, "bridge"))
DONE = b"data: [DONE]\n\n"
Script = Callable[[Any], None]


def _sse(sink: Any, delta: dict[str, str], finish: str | None = None) -> None:
    sink.write(f"data: {json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})}\n\n".encode())


def _stream(between: Callable[[], None] = lambda: None) -> Script:
    """200 SSE: первая дельта, вмешательство теста, штатное завершение."""

    def run(sink: Any) -> None:
        sink.start(200, [("Content-Type", "text/event-stream")])
        _sse(sink, {"content": "partial"})
        between()
        _sse(sink, {}, "stop")
        sink.write(DONE)

    return run


def _ok(sink: Any) -> None:
    body = json.dumps({"choices": [{"index": 0, "message": {"content": "ok"}, "finish_reason": "stop"}]}).encode()
    sink.start(200, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    sink.write(body)


def _refuse_429(_sink: Any) -> None:
    raise RouteRefusal(429, (("Retry-After", "3600"),), b'{"error":{"type":"rate_limit_error","message":"quota"}}')


class _Upstream(PassthroughAdapter):
    """Настоящий PassthroughAdapter, у которого вместо сети исполняется сценарий."""

    def __init__(self, backend_id: str, catalog: Callable[[], dict[str, Any]]) -> None:
        super().__init__(backend_id, {"base_url": "http://127.0.0.1:9/v1", "enabled": True}, catalog)
        self.script: Script = _ok
        self.calls = 0

    def handle(self, *, sink: Any, **_exchange: Any) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        self.calls += 1
        self.script(sink)


class _Registry:
    def __init__(self, adapters: dict[str, _Upstream]) -> None:
        self.by_id = adapters
        self.get = adapters.get

    def adapter_for_model(self, _model: str) -> _Upstream:
        return self.by_id[BACKENDS[0]]


@dataclass(frozen=True)
class Wire:
    raw: bytes

    @property
    def status(self) -> int:
        return int(self.raw.split(b" ", 2)[1]) if self.raw.startswith(b"HTTP/1.1 ") else 0

    status_lines = property(lambda self: self.raw.count(b"HTTP/1.1 "))


@dataclass
class Gateway:
    server: Any
    runtime: SlidingQuarantineRuntime
    upstreams: dict[str, _Upstream]
    model: dict[str, Any]
    paths: SqPaths
    locks: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)

    def configure(self, *, enabled: bool) -> None:
        policy = {"failure_threshold": 1, "file_lock_timeout_s": 0.05, "file_lock_poll_s": 0.01}
        self.paths.dynamic_config.write_text(json.dumps(
            {"BRIDGE_SLIDING_QUARANTINE_ENABLED": enabled, "sliding_quarantine": policy}), encoding="utf-8")

    def two_routes(self) -> None:
        routes = [{"route_id": name, "backend": name, "weight": 1, "priority": 0} for name in BACKENDS]
        self.model["routing"] = {"enabled": True, "routes": routes, "catalog_hash": routes_catalog_hash(routes)}

    def hold_mirror_lock(self) -> None:
        """Настоящая конкуренция за flock: любая публикация кэша даёт CacheLockError."""
        self.locks.enter_context(file_lock(self.runtime.mirror.lock_path))

    def expired_quarantine(self, pair: PairKey) -> None:
        """Карантин в прошлом: следующий гейт этой пары обязан сохранить восстановление."""
        self.runtime.record_outcome(pair, Outcome.FAIL_429, now_s=time.time() - 86_400)

    def post(self, **extra: object) -> Wire:
        payload = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "hi"}], **extra}).encode()
        close = "" if extra.get("stream") else "Connection: close\r\n"
        head = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: sq\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n{close}\r\n").encode()
        (accepted, client), received = socket.socketpair(), bytearray()
        with client:
            client.settimeout(5.0)
            self.server.process_request(accepted, ("127.0.0.1", 0))
            client.sendall(head + payload)
            with contextlib.suppress(TimeoutError, ConnectionResetError):
                while chunk := client.recv(65536):
                    received += chunk
        return Wire(bytes(received))


def _isolate_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                    upstreams: dict[str, _Upstream], model: dict[str, Any]) -> Any:
    host: Any = importlib.import_module("server")
    fleet = {**host.FLEET, "models": {**host.FLEET["models"], MODEL: model}}
    for name, value in (
        ("FLEET", fleet), ("BACKENDS", _Registry(upstreams)), ("_log", lambda _line: None),
        ("_auth_ok", lambda _handler: True),
        ("_PENALTY_TRACKER", ModelPenaltyTracker(tmp_path / "penalties.json")),
        ("_QUOTA_CB_CACHE", host.QuotaCircuitBreakerCache(tmp_path / "hub-quota.json")),
        ("_MODEL_NOTES_FILTER", host.ModelNotesFilter(tmp_path / "notes.md")),
    ):
        monkeypatch.setattr(host, name, value)
    return host


@pytest.fixture
def gateway(sq_isolation: SqPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Gateway]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BRIDGE_TRANSPORT_ROUTING_ENABLED", "1")
    model: dict[str, Any] = {"id": MODEL, "name": MODEL, "backend": BACKENDS[0], "context_window": 100000,
                             "max_tokens": 1000, "input": ["text"], "efforts": ["high"], "default_effort": "high"}
    upstreams = {name: _Upstream(name, lambda: {"models": {MODEL: model}, "order": [MODEL]}) for name in BACKENDS}
    host = _isolate_server(monkeypatch, tmp_path, upstreams, model)
    monkeypatch.setattr(passthrough_facade, "_RUNTIME", passthrough_facade._RuntimeState())  # pyright: ignore[reportPrivateUsage]
    runtime = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0.0),
                                       tmp_path / "sq-mirror.json", tmp_path / "sq-checkpoint.json")
    monkeypatch.setattr(sq_composition, "_runtime", runtime)
    srv = host.Server(("127.0.0.1", 0), host.Handler, bind_and_activate=False)
    result = Gateway(srv, runtime, upstreams, model, sq_isolation)
    result.configure(enabled=True)
    try:
        with result.locks:
            yield result
    finally:
        srv.server_close()


def _assert_single_terminated_stream(wire: Wire) -> None:
    assert (wire.status, wire.status_lines) == (200, 1), wire.raw
    assert wire.raw.endswith(DONE) and wire.raw.count(DONE) == 1, f"SSE оборван: {wire.raw!r}"
    assert b'"finish_reason": "stop"' in wire.raw or b'"error"' in wire.raw, wire.raw


@pytest.mark.parametrize(("warm", "allowed"), ((False, (503,)), (True, (200, 503))), ids=("cold", "warm"))
def test_c1_lock_error_before_headers_is_valid_http(gateway: Gateway, warm: bool, allowed: tuple[int, ...]) -> None:
    if warm:
        gateway.expired_quarantine(PAIR_A)
    gateway.hold_mirror_lock()
    wire = gateway.post()
    assert wire.raw, "0 байт EOF вместо HTTP-ответа"
    assert wire.status in allowed and wire.status_lines == 1, wire.raw


def test_c2_lock_error_after_sse_start_keeps_one_terminator(gateway: Gateway) -> None:
    assert gateway.runtime.is_enabled()

    def quarantine_mid_stream() -> None:
        gateway.hold_mirror_lock()
        gateway.runtime.record_outcome(PAIR_B, Outcome.FAIL_429)

    gateway.upstreams["sq-a"].script = _stream(quarantine_mid_stream)
    _assert_single_terminated_stream(gateway.post(stream=True))


def test_c3_corrupt_checkpoint_before_headers_is_503_not_400(gateway: Gateway) -> None:
    gateway.runtime.effects.checkpoint_path.write_bytes(b"{broken")
    wire = gateway.post()
    assert wire.status == 503 and wire.status_lines == 1, f"ложный клиентский отказ: {wire.raw!r}"


def test_c4_corrupt_checkpoint_after_200_emits_no_second_status(gateway: Gateway) -> None:
    gateway.configure(enabled=False)

    def hot_enable_over_corrupt_checkpoint() -> None:
        gateway.runtime.effects.checkpoint_path.write_bytes(b"{broken")
        gateway.configure(enabled=True)

    gateway.upstreams["sq-a"].script = _stream(hot_enable_over_corrupt_checkpoint)
    wire = gateway.post(stream=True)
    assert wire.status_lines == 1, f"второй HTTP-ответ в том же соединении: {wire.raw!r}"
    _assert_single_terminated_stream(wire)


def test_c5_control_quota_429_fails_over_to_second_route(gateway: Gateway) -> None:
    """Контроль стенда: без сбоя SQ отказ по квоте доходит до гейта второго маршрута."""
    gateway.two_routes()
    for upstream in gateway.upstreams.values():
        upstream.script = _refuse_429
    wire = gateway.post()
    assert (wire.status, wire.status_lines) == (429, 1), wire.raw
    assert [item.calls for item in gateway.upstreams.values()] == [1, 1]


def test_c5_quota_refusal_survives_sq_failure_on_failover(gateway: Gateway) -> None:
    gateway.two_routes()

    def refuse_then_break_sq(sink: Any) -> None:
        if sum(item.calls for item in gateway.upstreams.values()) == 1:
            gateway.expired_quarantine(PAIR_BRIDGE)
            gateway.hold_mirror_lock()
        _refuse_429(sink)

    for upstream in gateway.upstreams.values():
        upstream.script = refuse_then_break_sq
    wire = gateway.post()
    assert wire.raw, "0 байт EOF: известный 429 потерян"
    assert (wire.status, wire.status_lines) == (429, 1), wire.raw


def test_c5_known_quota_pair_is_not_allowed_when_sq_fails(gateway: Gateway) -> None:
    gateway.runtime.record_outcome(PAIR_A, Outcome.FAIL_429, retry_after_s=3600.0)
    gateway.expired_quarantine(PAIR_BRIDGE)
    gateway.hold_mirror_lock()
    wire = gateway.post()
    assert wire.raw, "0 байт EOF вместо отказа по квоте"
    assert wire.status in (429, 503) and wire.status_lines == 1, wire.raw
    assert gateway.upstreams["sq-a"].calls == 0, "fail-open: квотная пара допущена к upstream"


def test_c6_startup_checkpoint_not_persisted_is_503(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blue/green-гонка: соперник публикует старшую эпоху между load и save в restore()."""
    rival = HealthCheckpointStore(gateway.runtime.effects.checkpoint_path, config=ConfigSnapshot())
    save = gateway.runtime.checkpoint.save

    def racing_save(envelope: CheckpointEnvelope) -> bool:
        assert rival.save(CheckpointEnvelope("rival-generation", envelope.epoch + 1, envelope.saved_at_s, ()))
        return save(envelope)

    monkeypatch.setattr(gateway.runtime.checkpoint, "save", racing_save)
    wire = gateway.post()
    assert wire.raw, "0 байт EOF на sq_startup_checkpoint_not_persisted"
    assert (wire.status, wire.status_lines) == (503, 1), wire.raw


def test_c7_client_value_error_is_still_400(gateway: Gateway) -> None:
    gateway.two_routes()
    assert gateway.post().status == 200, "стенд: без seed двухмаршрутный запрос обязан проходить"
    wire = gateway.post(transport_seed=12345)
    assert (wire.status, wire.status_lines) == (400, 1), wire.raw
    assert b"invalid transport controls" in wire.raw
    assert sum(item.calls for item in gateway.upstreams.values()) == 1


def test_b11_sq_failure_inside_attempt_does_not_penalize_route_cb(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_ROUTE_CB_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_FAILURE_THRESHOLD", "1")
    penalized: list[object] = []
    record_failure = RouteCB.record_failure

    def spy(breaker: RouteCB, key: Any, *args: Any, **kwargs: Any) -> str:
        penalized.append(key)
        return record_failure(breaker, key, *args, **kwargs)

    monkeypatch.setattr(RouteCB, "record_failure", spy)
    gateway.two_routes()
    _ = [gateway.expired_quarantine(pair) for pair in (PAIR_A, PAIR_B)]
    gateway.hold_mirror_lock()
    wire = gateway.post()
    assert penalized == [], f"внутренний сбой SQ засчитан маршруту: {penalized}"
    assert wire.raw, "0 байт EOF вместо HTTP-ответа"
