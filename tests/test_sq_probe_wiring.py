from __future__ import annotations

import http.client
import json
import time
from collections.abc import Iterator
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Semaphore, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from core import sq_probe_runner, sq_probe_senders
from core.backend_adapter import TurnContext
from core.gopro_credentials import GoProCredentials
from core.gopro_limits import load_gopro_limits
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable
from core.sq_probe_http import PassthroughProbeAdapter
from core.sq_probe_wiring import ProbeRegistryWiring
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from core.stdio_resident.codex_driver import CodexAppServerV2Driver
from tests.sq_test_support import (
    SqPaths,
    Stoppable,
    sq_isolation as sq_isolation,
    sq_runtimes as sq_runtimes,
)


@pytest.fixture
def runtime(
    sq_isolation: SqPaths, sq_runtimes: list[Stoppable], monkeypatch: pytest.MonkeyPatch
) -> SlidingQuarantineRuntime:
    monkeypatch.setenv("BRIDGE_SQ_ENABLED", "true")
    monkeypatch.setenv("BRIDGE_SQ_FAILURE_THRESHOLD", "1")
    result = SlidingQuarantineRuntime()
    sq_runtimes.append(result)
    return result


@pytest.fixture
def http_stub(sq_isolation: SqPaths) -> Iterator[tuple[int, list[Any]]]:
    requests: list[Any] = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            payload = json.loads(raw) if raw else {}
            requests.append((self.path, dict(self.headers), payload))
            choice = {"message": {"content": "OK"}, "finish_reason": "stop"}
            body = {"choices": [choice]}
            if self.path == "/v1/token":
                body = {"tok": "test-access-token", "exp": time.time() + 3600}
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)
        assert not worker.is_alive()


def source(transport: str, kind: str, port: int = 0) -> Any:
    catalog = {"models": {"probe-model": {"upstream_model": "target-model"}}}
    return SimpleNamespace(
        id=transport, kind=kind, config={}, host=None, max_concurrent=1,
        active_count=lambda: 0, get_models=lambda: [SimpleNamespace(id="probe-model")],
        _catalog_source=lambda: catalog, _uses_responses_api=lambda: False,
        _configure_endpoint=lambda: None, _port=port, _host="127.0.0.1", _base_path="/v1",
        _upstream_key="test-api-key", _upstream_headers=lambda *_args: {},
        _slots=Semaphore(1),
    )


def wire(runtime: SlidingQuarantineRuntime, sources: list[Any]) -> ProbeRegistryWiring:
    wiring = ProbeRegistryWiring(
        lambda: SimpleNamespace(adapters=lambda: tuple(sources)), runtime.dispatcher,
        runtime.invalidate_transport, register_transport=runtime.register_transport,
        cache_path=runtime.mirror.cache_path,
    )
    runtime.wiring = wiring
    wiring.refresh()
    return wiring


def target(transport: str, kind: str, epoch: int) -> ProbeTarget:
    pair = PairKey("probe-model", transport)
    return ProbeTarget(pair, kind, True, epoch, deadline_s=1, cleanup_s=0.1)


class _LocalTLS(http.client.HTTPConnection):
    """Подменяет HTTPSConnection на локальный HTTP для тестового стенда."""

    def __init__(self, host: str, port: int, timeout: float, context: object) -> None:
        del context
        super().__init__(host, port, timeout=timeout)


def _configure_gopro(adapter: Any, port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Настроить GoPro-адаптер и подменить сеть и учётные данные в тесте."""
    defaults = json.loads(Path("adapters/gigachat_gopro_defaults.json").read_text())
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
    """Фейковый stdio-адаптер, фиксирующий изолированные ходы."""

    def __init__(
        self, _turns: list[TurnContext], _closed: list[float], *_a: Any, **_kw: Any,
    ) -> None:
        """Сохранить списки наблюдаемых ходов и завершений."""
        self._turns = _turns
        self._closed = _closed

    def configure_probe(self, probe: ProbeTarget, cancelled: object) -> None:
        """Проверить включённый зонд с положительным дедлайном."""
        assert probe.enabled and probe.deadline_s > 0

    def execute_turn(self, ctx: TurnContext, sink: object) -> Any:
        """Записать ход и вернуть успешный завершённый ответ."""
        self._turns.append(ctx)
        assert Path(ctx.cwd).is_dir()
        return SimpleNamespace(
            state="done", rc=0, text="OK", reasoning="", tool_calls=[]
        )

    def shutdown(self, *, timeout_s: float) -> None:
        """Записать таймаут завершения адаптера."""
        self._closed.append(timeout_s)


def _assert_isolated_turns(turns: list[TurnContext], probe: ProbeTarget) -> None:
    """Проверить контракт изоляции каждого переданного хода."""
    for ctx in turns:
        assert ctx.conversation_ephemeral
        assert not ctx.emulate_tools and ctx.tool_schemas is None
        assert ctx.model == "target-model" and ctx.backend == "codex"
        assert ctx.rid == ctx.turn_id == ctx.conversation_id
        assert ctx.cancel_event is probe.cancel_event
        assert ctx.idle_timeout_s == ctx.safety_cap_s == probe.deadline_s
        assert not Path(ctx.cwd).exists()


@pytest.mark.parametrize("kind", ["passthrough", "gigachat_gopro_openai"])
def test_configured_http_real_dispatch(
    runtime: SlidingQuarantineRuntime,
    http_stub: tuple[int, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """VER-006: real wiring/dispatcher/sender performs a direct model completion."""
    port, requests = http_stub
    adapter = source("configured-http", kind, port)
    expected_path = "/v1/chat/completions"
    if kind == "gigachat_gopro_openai":
        expected_path = "/openai/v1/chat/completions"
        _configure_gopro(adapter, port, monkeypatch)
    wiring = wire(runtime, [adapter])
    try:
        probe = target(adapter.id, kind, runtime.epoch_owner.epoch)
        assert runtime.dispatcher.ready(probe)
        result = runtime.dispatcher.dispatch(probe, time.time())
        assert result.outcome is Outcome.SUCCESS
        path, headers, payload = requests[-1]
        assert path == expected_path
        assert payload["model"] == "target-model" and payload["stream"] is False
        assert payload["messages"] == [{"role": "user", "content": "OK"}]
        assert "tools" not in payload and payload["max_tokens"] == probe.max_tokens
        assert headers["Authorization"] == "Bearer " + (
            "test-api-key" if kind == "passthrough" else "test-access-token"
        )
        assert len(requests) == (1 if kind == "passthrough" else 2)
    finally:
        wiring.close()


def test_stdio_real_runner_uses_isolated_turn_contract(
    runtime: SlidingQuarantineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-006: dispatch crosses the configured runner into a private adapter turn."""
    turns: list[TurnContext] = []
    closed: list[float] = []
    adapter = source("codex", "stdio_resident")
    adapter._cli_argv = ["fake-cli"]
    adapter.preflight_check = lambda: True
    adapter.qualify = lambda: SimpleNamespace(ok=True)
    adapter._driver = CodexAppServerV2Driver()
    monkeypatch.setattr(
        sq_probe_runner,
        "_ProbeAdapter",
        partial(_FakeStdioProbeAdapter, turns, closed),
    )
    wiring = wire(runtime, [adapter])
    try:
        probe = target("codex", "stdio_resident", runtime.epoch_owner.epoch)
        for _ in range(2):
            assert (
                runtime.dispatcher.dispatch(probe, time.time()).outcome
                is Outcome.SUCCESS
            )
        assert len(turns) == len(closed) == 2
        assert turns[0].conversation_id != turns[1].conversation_id
        _assert_isolated_turns(turns, probe)
        assert closed == [probe.cleanup_s] * 2
    finally:
        wiring.close()


def test_registry_replacement_invalidates_queued_work(
    runtime: SlidingQuarantineRuntime,
) -> None:
    """VER-006: replacement and removal fence queued work for stale bindings."""
    sources = [source(name, "stdio_resident") for name in ("agy", "claude-p", "codex")]
    wiring = wire(runtime, sources)
    try:
        assert set(wiring.bindings) == {"agy", "claude-p", "codex"}
        kinds = {b.backend_kind for b in wiring.bindings.values()}
        assert kinds == {"stdio_resident"}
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
        assert set(wiring.bindings) == {"agy"}
        assert wiring.bindings["agy"].source is sources[0]
        assert wiring.bindings["agy"].adapter is not previous.adapter
        assert not runtime.scheduler.queued_intents()
        current = runtime.owner.snapshot(pair)
        assert current is not None
        assert current.recovery_generation > old.recovery_generation
        assert previous.executor.cancel_event.is_set()
    finally:
        wiring.close()


@pytest.mark.parametrize("binding", ["absent", "unconfigured", "became-unavailable"])
def test_unavailable_probe_does_not_change_health(
    runtime: SlidingQuarantineRuntime,
    binding: str,
) -> None:
    """VER-006: no physical attempt means no failure, TTL slide, or last-probe stamp."""
    class Unavailable:
        def ready(self, target: ProbeTarget) -> bool:
            return True

        def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
            raise ProbeUnavailable("credentials disappeared before send")

    pair = PairKey("probe-model", "missing")
    if binding != "absent":
        adapter = (
            PassthroughProbeAdapter() if binding == "unconfigured" else Unavailable()
        )
        runtime.register_transport(pair.transport_id, "passthrough", adapter)
    runtime.record_outcome(pair, Outcome.FAIL_429)
    before = runtime.owner.snapshot(pair)
    assert before is not None and before.state is HealthState.QUARANTINED
    assert runtime.tick() == 0
    assert runtime.owner.snapshot(pair) == before
    assert before.last_probe_at_s == 0
    assert not runtime.scheduler.active_leases()
