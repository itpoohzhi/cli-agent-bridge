from __future__ import annotations

import http.client
import json
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Semaphore, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from core import sq_probe_runner, sq_probe_senders
from core.backend_adapter import TurnContext
from core.gopro_credentials import GoProCredentials
from core.gopro_limits import load_gopro_limits
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_policy import DEFAULT_PROBE_DEADLINE_S
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable
from core.sq_probe_http import PassthroughProbeAdapter
from core.sq_probe_wiring import ProbeRegistryWiring
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from tests.sq_test_support import SqPaths, Stoppable
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config
from tests.sq_test_support import sq_runtimes as sq_runtimes

HttpRequests = list[tuple[str, dict[str, str], dict[str, object]]]

@pytest.fixture
def runtime(sq_isolation: SqPaths, sq_runtimes: list[Stoppable], monkeypatch: pytest.MonkeyPatch) -> SlidingQuarantineRuntime:
    del sq_isolation
    monkeypatch.setenv("BRIDGE_SQ_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SQ_FAILURE_THRESHOLD", "1")
    result = SlidingQuarantineRuntime()
    sq_runtimes.append(result)
    return result

@contextmanager
def _probe_http_stub(status: int = 200, delay_s: float = 0.0) -> Iterator[tuple[int, HttpRequests]]:
    """Поднимает локальный HTTP-стенд с настраиваемым статусом и задержкой."""
    requests: HttpRequests = []
    stop = Event()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.path, dict(self.headers), json.loads(raw) if raw else {}))
            if delay_s:
                stop.wait(delay_s)
            token = self.path == "/v1/token"
            body: dict[str, object] = {"tok": "test-access-token", "exp": time.time() + 3600} if token else ({"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]} if status == 200 else {"error": "upstream"})
            encoded = json.dumps(body).encode()
            try:
                self.send_response(200 if token else status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
            except OSError:
                return
        def log_message(self, format: str, *args: object) -> None:
            del format, args
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_port, requests
        finally:
            stop.set()
            server.shutdown()
            worker.join(1)
            assert not worker.is_alive()

@pytest.fixture
def http_stub(sq_isolation: SqPaths) -> Iterator[tuple[int, HttpRequests]]:
    del sq_isolation
    with _probe_http_stub() as stub:
        yield stub

def source(transport: str, kind: str, port: int = 0) -> SimpleNamespace:
    catalog = {"models": {"probe-model": {"upstream_model": "target-model"}}}
    return SimpleNamespace(
        id=transport, kind=kind, config={}, host=None, max_concurrent=1,
        active_count=lambda: 0, get_models=lambda: [SimpleNamespace(id="probe-model")],
        _catalog_source=lambda: catalog, _uses_responses_api=lambda: False,
        _configure_endpoint=lambda: None, _port=port, _host="127.0.0.1", _base_path="/v1",
        _upstream_key="test-api-key", _upstream_headers=lambda *_args: {}, _slots=Semaphore(1),
    )

def wire(runtime: SlidingQuarantineRuntime, sources: list[SimpleNamespace]) -> ProbeRegistryWiring:
    wiring = ProbeRegistryWiring(
        lambda: SimpleNamespace(adapters=lambda: tuple(sources)), runtime.dispatcher,
        runtime.invalidate_transport, register_transport=runtime.register_transport,
        cache_path=runtime.mirror.cache_path,
    )
    runtime.wiring = wiring
    wiring.refresh()
    return wiring

def target(transport: str, kind: str, epoch: int) -> ProbeTarget:
    return ProbeTarget(PairKey("probe-model", transport), kind, True, epoch, deadline_s=1, cleanup_s=0.1)

class _LocalTLS(http.client.HTTPConnection):
    """Подменяет HTTPSConnection на локальный HTTP для тестового стенда."""
    def __init__(self, host: str, port: int, timeout: float, context: object) -> None:
        del context
        super().__init__(host, port, timeout=timeout)

def _configure_gopro(adapter: SimpleNamespace, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = json.loads(Path("adapters/gigachat_gopro_defaults.json").read_text(encoding="utf-8"))
    limits = load_gopro_limits({**defaults, "safety_cap_s": 10.0})
    adapter._gopro_limits, adapter._allow = limits, ()
    adapter._base_url = base_url = f"https://127.0.0.1:{port}"
    adapter._gopro_slots = Semaphore(1)
    adapter.preflight = lambda: SimpleNamespace(ok=True)
    adapter._chat_path = lambda: limits.openai_chat_path
    adapter._build_payload = lambda req, *_args: json.dumps(req).encode()
    creds = GoProCredentials("test", base_url, "test-id", "test-secret")
    monkeypatch.setattr(sq_probe_senders, "load_gopro_credentials", lambda *_: creds)
    monkeypatch.setattr(sq_probe_senders, "resolve_ca_file", lambda *_: None)
    monkeypatch.setattr(http.client, "HTTPSConnection", _LocalTLS)

class _FakeStdioProbeAdapter:
    """Фиксирует изолированные ходы и завершения stdio-адаптера."""
    def __init__(self, _turns: list[TurnContext], _closed: list[float], *_a: object, **_kw: object) -> None:
        self._turns, self._closed = _turns, _closed

    def configure_probe(self, probe: ProbeTarget, cancelled: object) -> None:
        assert probe.enabled and probe.deadline_s > 0

    def execute_turn(self, ctx: TurnContext, sink: object) -> SimpleNamespace:
        self._turns.append(ctx)
        assert Path(ctx.cwd).is_dir()
        return SimpleNamespace(state="done", rc=0, text="OK", reasoning="", tool_calls=[])

    def shutdown(self, *, timeout_s: float) -> None:
        self._closed.append(timeout_s)

def _assert_isolated_turns(turns: list[TurnContext], probe: ProbeTarget) -> None:
    for ctx in turns:
        assert ctx.conversation_ephemeral and not ctx.emulate_tools and ctx.tool_schemas is None
        assert ctx.model == "target-model" and ctx.backend == "codex"
        assert ctx.rid == ctx.turn_id == ctx.conversation_id
        assert ctx.cancel_event is probe.cancel_event
        assert ctx.idle_timeout_s == ctx.safety_cap_s == probe.deadline_s
        assert not Path(ctx.cwd).exists()

def _isolated_runtime(sq_isolation: SqPaths, sq_publish_config: Callable[..., object], sq_runtimes: list[Stoppable]) -> SlidingQuarantineRuntime:
    sq_publish_config({"sliding_quarantine": {"enabled": True, "failure_threshold": 1, "min_samples": 1, "quarantine_ttl_s": 0.0, "probe_interval_s": 1.0}})
    result = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0), sq_isolation.quota_cache, sq_isolation.checkpoint)
    sq_runtimes.append(result)
    return result

def _run_scheduled_probe(runtime: SlidingQuarantineRuntime, pair: PairKey, done: Callable[[Any], bool], timeout_s: float = 2.0) -> Any:
    """Запускает планировщик и ожидает завершения пробы без утечки лиза."""
    dispatched = runtime.tick()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = runtime.owner.snapshot(pair)
        if snap is not None and done(snap) and not runtime.scheduler.active_leases():
            return snap
        if dispatched == 0:
            dispatched = runtime.tick()
        time.sleep(0.01)
    return runtime.owner.snapshot(pair)

@pytest.mark.parametrize("kind", ["passthrough", "gigachat_gopro_openai"])
def test_configured_http_real_dispatch(runtime: SlidingQuarantineRuntime, http_stub: tuple[int, HttpRequests], monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """VER-006: реальная цепочка отправки выполняет прямой запрос модели."""
    port, requests = http_stub
    adapter = source("configured-http", kind, port)
    expected_path = "/v1/chat/completions"
    if kind == "gigachat_gopro_openai":
        expected_path = "/openai/v1/chat/completions"
        _configure_gopro(adapter, port, monkeypatch)
    with closing(wire(runtime, [adapter])):
        probe = target(adapter.id, kind, runtime.epoch_owner.epoch)
        assert runtime.dispatcher.ready(probe)
        result = runtime.dispatcher.dispatch(probe, time.time())
        assert result.outcome is Outcome.SUCCESS
        path, headers, payload = requests[-1]
        assert path == expected_path and payload["model"] == "target-model" and payload["stream"] is False
        assert payload["messages"] == [{"role": "user", "content": "OK"}]
        assert "tools" not in payload and payload["max_tokens"] == probe.max_tokens
        assert headers["Authorization"] == "Bearer " + ("test-api-key" if kind == "passthrough" else "test-access-token")
        assert len(requests) == (1 if kind == "passthrough" else 2)

def test_cancel_during_completion_check_raises_binding_removed(http_stub: tuple[int, HttpRequests], monkeypatch: pytest.MonkeyPatch) -> None:
    sender = sq_probe_senders.ConfiguredHttpProbeSender(source("configured-http", "passthrough", http_stub[0]))
    def _cancel(_body: str) -> str | None:
        sender.cancel_event.set()
        return None
    monkeypatch.setattr(sq_probe_senders, "probe_completion_reason", _cancel)
    with pytest.raises(ProbeUnavailable, match="probe_binding_removed"):
        _ = sender(target("configured-http", "passthrough", 1), {"messages": [{"role": "user", "content": "OK"}]}, 1.0)
    assert sender.cancel_event.is_set() and len(http_stub[1]) == 1

def test_stdio_real_runner_uses_isolated_turn_contract(runtime: SlidingQuarantineRuntime, monkeypatch: pytest.MonkeyPatch) -> None:
    """VER-006: исполнитель запускает отдельный изолированный ход адаптера."""
    turns: list[TurnContext] = []
    closed: list[float] = []
    adapter = source("codex", "stdio_resident")
    adapter._cli_argv = ["fake-cli"]
    adapter.preflight_check = lambda: True
    adapter.qualify = lambda: SimpleNamespace(ok=True)
    adapter._driver = CodexAppServerV2Driver()
    monkeypatch.setattr(sq_probe_runner, "_ProbeAdapter", partial(_FakeStdioProbeAdapter, turns, closed))
    with closing(wire(runtime, [adapter])):
        probe = target("codex", "stdio_resident", runtime.epoch_owner.epoch)
        for _ in range(2):
            assert runtime.dispatcher.dispatch(probe, time.time()).outcome is Outcome.SUCCESS
        assert len(turns) == len(closed) == 2 and turns[0].conversation_id != turns[1].conversation_id
        _assert_isolated_turns(turns, probe)
        assert closed == [probe.cleanup_s] * 2

def test_registry_replacement_invalidates_queued_work(runtime: SlidingQuarantineRuntime) -> None:
    """VER-006: замена и удаление привязок отменяют устаревшие задания."""
    sources = [source(name, "stdio_resident") for name in ("agy", "claude-p", "codex")]
    with closing(wire(runtime, sources)) as wiring:
        assert set(wiring.bindings) == {"agy", "claude-p", "codex"}
        assert {b.backend_kind for b in wiring.bindings.values()} == {"stdio_resident"}
        assert len({id(b.adapter) for b in wiring.bindings.values()}) == 3
        pair = PairKey("probe-model", "agy")
        runtime.record_outcome(pair, Outcome.FAIL_429)
        old = runtime.owner.snapshot(pair)
        assert old is not None
        runtime.scheduler.enqueue(pair, old.epoch, time.time(), old.recovery_generation)
        assert runtime.scheduler.queued_intents()
        previous = wiring.bindings["agy"]
        sources[:] = [source("agy", "stdio_resident")]
        wiring.refresh()
        assert set(wiring.bindings) == {"agy"} and wiring.bindings["agy"].source is sources[0]
        assert wiring.bindings["agy"].adapter is not previous.adapter and not runtime.scheduler.queued_intents()
        current = runtime.owner.snapshot(pair)
        assert current is not None and current.recovery_generation > old.recovery_generation
        assert previous.executor.cancel_event.is_set()

@pytest.mark.parametrize("binding", ["absent", "unconfigured", "became-unavailable"])
def test_unavailable_probe_does_not_change_health(runtime: SlidingQuarantineRuntime, binding: str) -> None:
    """VER-006: без физической попытки состояние, TTL и время пробы неизменны."""
    class Unavailable:
        def ready(self, target: ProbeTarget) -> bool:
            return True
        def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
            raise ProbeUnavailable("credentials disappeared before send")
    pair = PairKey("probe-model", "missing")
    if binding != "absent":
        runtime.register_transport(pair.transport_id, "passthrough", PassthroughProbeAdapter() if binding == "unconfigured" else Unavailable())
    runtime.record_outcome(pair, Outcome.FAIL_429)
    before = runtime.owner.snapshot(pair)
    assert before is not None and before.state is HealthState.QUARANTINED
    assert runtime.tick() == 0 and runtime.owner.snapshot(pair) == before
    assert before.last_probe_at_s == 0 and not runtime.scheduler.active_leases()

def test_scheduled_probe_recovers_to_live_without_generation_change(sq_isolation: SqPaths, sq_publish_config: Callable[..., object], sq_runtimes: list[Stoppable]) -> None:
    """Плановая проба восстанавливает модель без смены эпохи."""
    assert DEFAULT_PROBE_DEADLINE_S <= 105.0 and 300.0 + DEFAULT_PROBE_DEADLINE_S <= 405.0
    rt = _isolated_runtime(sq_isolation, sq_publish_config, sq_runtimes)
    with _probe_http_stub(200) as (port, requests):
        with closing(wire(rt, [source("configured-http", "passthrough", port)])):
            pair = PairKey("probe-model", "configured-http")
            rt.record_outcome(pair, Outcome.FAIL_429)
            before = rt.owner.snapshot(pair)
            assert before is not None and before.state is HealthState.QUARANTINED
            time.sleep(0.01)
            after = _run_scheduled_probe(rt, pair, lambda s: s.state is HealthState.LIVE)
            assert len(requests) == 1 and after is not None and after.state is HealthState.LIVE
            assert after.epoch == before.epoch and after.recovery_generation == before.recovery_generation + 1
            assert after.last_probe_at_s == 0.0 and not rt.scheduler.active_leases()

@pytest.mark.parametrize("case", [500, 502, 503, "timeout"])
def test_wiring_http_5xx_and_timeout_keep_quarantined(runtime: SlidingQuarantineRuntime, case: int | str) -> None:
    """HTTP 5xx и таймаут удерживают карантин без ложного восстановления."""
    status, delay_s = (200, 0.5) if isinstance(case, str) else (case, 0.0)
    with _probe_http_stub(status, delay_s) as (port, requests):
        with closing(wire(runtime, [source("configured-http", "passthrough", port)])):
            pair = PairKey("probe-model", "configured-http")
            runtime.record_outcome(pair, Outcome.FAIL_429)
            before = runtime.owner.snapshot(pair)
            assert before is not None and before.state is HealthState.QUARANTINED
            now_s = time.time()
            probe = ProbeTarget(pair, "passthrough", True, before.epoch, deadline_s=0.08 if isinstance(case, str) else 1.0, cleanup_s=0.02)
            runtime.owner.acquire_probe(pair, now_s, before.epoch, before.recovery_generation)
            result = runtime.dispatcher.dispatch(probe, now_s)
            runtime.owner.apply_probe_result(result, before.recovery_generation)
            after = runtime.owner.snapshot(pair)
            assert len(requests) == 1 and after is not None and after.state is HealthState.QUARANTINED
            assert after.recovery_generation == before.recovery_generation and after.last_probe_at_s >= now_s
            if isinstance(case, str):
                assert result.outcome is Outcome.FAIL_TIMEOUT
            else:
                assert result.outcome is not Outcome.SUCCESS and result.status_code == case
            assert not runtime.scheduler.active_leases()
