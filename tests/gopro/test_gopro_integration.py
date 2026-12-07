"""Синтетическая интеграция GoPro: изоляция, ограничения и резервный маршрут.

Сеть заменена HTTPResponse поверх socketpair; кодеки, транспорт и маршрутизатор
исполняются настоящие. Полный CI запускает внешний orchestrator: этот модуль
не запускает subprocess и не утверждает, что внешние проверки уже пройдены.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar, cast, final

import pytest

import server
from adapters import ADAPTER_KINDS
from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from adapters.gigachat_gopro_openai_adapter import GigaChatGoProOpenAIAdapter
from core import passthrough_facade as facade
from core.backend_adapter import PreSendTransientError, build_catalog
from core.fleet_compiler import compile_from_disk
from core.gopro_credentials import GoProCredentials
from core.gopro_errors import GoProUpstreamError
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_sse import iter_gopro_chunks
from core.gopro_token_manager import GigaChatTokenManager
from core.gopro_transport import GoProTransport
from core.http_post_context import PostHandler, PostHost, PostRequestContext
from core.http_post_routing import resolve_post_route
from core.provider_manifest import load_manifests

_T = TypeVar("_T")


def _const(value: _T) -> Callable[..., _T]:
    def _fn(*_args: object, **_kwargs: object) -> _T:
        return value

    return _fn


def _identity(value: object) -> object:
    return value


@pytest.mark.parametrize("model_id", ["gigachat-4-708b-a41-openai", "gigachat-4-708b-a41"])
def test_catalog_models_get_and_openai_route(
    model_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Оба публичных ID доступны через GET и ведут в корпоративный OpenAI."""
    compiled = compile_from_disk(kinds=ADAPTER_KINDS)
    catalog = build_catalog(compiled.fleet, ADAPTER_KINDS)
    model = catalog["models"].get(model_id)
    assert model is not None, f"{model_id} отсутствует в каталоге"
    assert model["backend"] == "gigachat-corp"
    config = catalog["backends"][model["backend"]]
    assert config["kind"] == "gigachat_gopro_openai"
    adapter = GigaChatGoProOpenAIAdapter("gigachat-corp", config, lambda: catalog)
    monkeypatch.setattr(server, "FLEET", catalog)
    monkeypatch.setattr(server, "BACKENDS", SimpleNamespace(
        models=lambda: [(adapter, item) for item in adapter.get_models()],
    ))
    monkeypatch.setattr(server, "_auth_ok", _const(True))
    monkeypatch.setattr(server, "ADVERTISED_EFFORT_ALIASES", ())
    monkeypatch.setattr(server, "_EFFORT_SPECS_CACHE", (None, {}))
    replies: list[tuple[int, dict[str, object]]] = []

    def send(status: int, payload: dict[str, object], **_kwargs: object) -> None:
        replies.append((status, payload))

    handler = SimpleNamespace(path="/v1/models", headers={}, _send=send)
    assert server.Handler._handle_models_get(handler)
    status, payload = replies.pop()
    assert status == 200 and payload["object"] == "list"
    cards = cast("list[dict[str, object]]", payload["data"])
    assert model_id in {card["id"] for card in cards}
    body = {
        "model": model_id, "messages": [{"role": "user", "content": "Привет"}],
    }
    handler.path = "/v1/chat/completions"
    handler._telemetry_meta = _const(None)
    server_any: Any = server
    context = PostRequestContext(
        cast("PostHandler", cast("object", handler)),
        cast("PostHost", server_any),
    )
    context.prepare_route(json.dumps(body).encode(), body)
    route = resolve_post_route(context)
    assert route is not None and route.model_id == model_id and route.alias is None
    assert route.model["backend"] == "gigachat-corp"
    prepared = adapter._prepare(route.request, {})
    assert prepared[3] == model_id
    assert json.loads(prepared[4])["model"] == "GigaChat-4-708B-A41B"


@pytest.fixture
def settings() -> tuple[GoProLimits, dict[str, object]]:
    """Читает размеры, origin, конкурентность и таймауты из SSOT."""
    defaults_path = Path(__file__).resolve().parents[2] / "adapters" / "gigachat_gopro_defaults.json"
    raw = cast("object", json.loads(defaults_path.read_text("utf-8")))
    assert isinstance(raw, Mapping)
    defaults = dict(cast("Mapping[str, object]", raw))
    manifests = load_manifests(kinds=ADAPTER_KINDS).manifests
    manifest = next(m for m in manifests if m.provider_id == "gigachat-corp")
    bridge = manifest.transport.bridge
    assert bridge is not None
    defaults["safety_cap_s"] = bridge.safety_cap_s
    allow = [{"scheme": e.scheme, "host": e.host, "port": e.port, "path_prefix": e.path_prefix} for e in manifest.allow_base_url]
    config: dict[str, object] = {
        "base_url": bridge.base_url, "idle_timeout_s": bridge.idle_timeout_s,
        "safety_cap_s": bridge.safety_cap_s, "max_concurrent": manifest.max_concurrent,
        "zero_canon_attested": True, "allow_base_url": allow,
    }
    return load_gopro_limits(defaults), config


@final
class Sink:
    """Сохраняет downstream без зависимости от HTTP-сервера."""

    def __init__(self) -> None:
        self.accepts_presend_errors: bool = True
        self.status: int = int()
        self.headers: list[tuple[str, str]] = []
        self.body: bytearray = bytearray()

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        assert not self.status
        self.status, self.headers = status, headers

    def write(self, data: bytes) -> None:
        self.body.extend(data)

    def client_gone(self) -> bool:
        return False


def frame(event: str, payload: Mapping[str, object]) -> bytes:
    """Кодирует синтетический GoPro SSE без эксплуатационных констант."""
    return ("event: " + event + "\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode()


@contextmanager
def response_for(body: bytes) -> Generator[HTTPResponse, None, None]:
    """Даёт настоящий HTTPResponse с доступным транспортному коду сокетом."""
    reader, writer = socket.socketpair()
    payload = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + body

    def feed() -> None:
        try:
            writer.sendall(payload)
            writer.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    response = HTTPResponse(reader)
    try:
        response.begin()
        yield response
    finally:
        response.close()
        try:
            reader.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        reader.close()
        feeder.join()
        writer.close()


def transport_for(limits: GoProLimits, config: Mapping[str, object], monkeypatch: pytest.MonkeyPatch) -> GoProTransport:
    """Подменяет только получение токена; проверки origin остаются настоящими."""
    monkeypatch.setattr(GigaChatTokenManager, "get_token", _const("synthetic-token"))
    creds = GoProCredentials("prod", cast("str", config["base_url"]), "synthetic-user", "synthetic-key")
    entries = cast("list[Mapping[str, object]]", config["allow_base_url"])
    return GoProTransport(creds, limits, entries, max_concurrent=cast("int", config["max_concurrent"]), idle_timeout_s=cast("float", config["idle_timeout_s"]))


def _canary_headers(zero_canon: bool) -> dict[str, str]:
    return {
        "X-Review-Profile": "Zero-Canon" if zero_canon else "standard",
        "X-Bridge-Session-Class": "session-canary", "X-Turn-Id": "turn-canary",
        "X-Bridge-Attestation": "attestation-canary", "X-Subagent-ID": "subagent-canary",
    }


@pytest.mark.parametrize("zero_canon", [False, True])
def test_ver015_adapter_canaries(
    settings: tuple[GoProLimits, dict[str, object]],
    monkeypatch: pytest.MonkeyPatch, zero_canon: bool,
) -> None:
    """Пять служебных canary и клиентский auth не достигают upstream."""
    limits, config = settings
    model_id, upstream = "synthetic-model", "synthetic-upstream"
    catalog: dict[str, object] = {"models": {model_id: {"backend": "synthetic-gopro", "upstream_model": upstream}}}
    adapter = GigaChatGoProAdapter("synthetic-gopro", config, _const(catalog))
    transport = transport_for(limits, config, monkeypatch)
    monkeypatch.setattr(GigaChatGoProAdapter, "_get_transport", _const(transport))
    canaries = _canary_headers(zero_canon)
    captured: list[tuple[object, ...]] = []
    wire = frame("response.message.delta", {"delta": {"content": "Ответ"}}) + frame("response.done", {"finish_reason": "stop"})
    with response_for(wire) as response:
        def open_once(*args: object) -> HTTPResponse:
            captured.append(args[1:])
            return response

        monkeypatch.setattr(GoProTransport, "_open_once", open_once)
        sink = Sink()
        req = {"model": model_id, "messages": [{"role": "user", "content": "Проверка"}],
               "prompt_cache_key": "cache-canary", "stream": False}
        adapter.handle(path="/v1/chat/completions", raw_body=b"", request=req,
                       headers={**canaries, "Authorization": "Bearer client-canary"}, sink=sink)
    assert sink.status == 200 and ("Content-Type", "application/json") in sink.headers
    parsed = cast("dict[str, object]", json.loads(sink.body.decode()))
    choices = cast("list[dict[str, object]]", parsed["choices"])
    assert cast("dict[str, object]", choices[0]["message"])["content"] == "Ответ" and len(captured) == 1
    assert parsed["model"] == model_id
    path, body, token, request_id, session_id = captured[0]
    assert path == limits.chat_path and token == "synthetic-token"
    assert isinstance(body, bytes) and isinstance(session_id, str) and request_id
    assert session_id.startswith("bridge-zc-" if zero_canon else "bridge-k-")
    assert all(v not in body.decode() for v in (*canaries.values(), "client-canary", "cache-canary"))
    assert transport.active_count() == 0 and adapter.validate_client_token("client-canary") is False


def _assert_slot_saturation(
    transport: GoProTransport, limits: GoProLimits, capacity: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    with response_for(b"") as response:
        monkeypatch.setattr(GoProTransport, "_open_once", _const(response))
        with ExitStack() as stack:
            for _ in range(capacity):
                _ = stack.enter_context(transport.open(limits.models_path, b""))
            assert transport.active_count() == capacity
            with pytest.raises(PreSendTransientError):
                with transport.open(limits.models_path, b""):
                    pytest.fail("saturation waited instead of failing before send")
            assert transport.active_count() == capacity
    assert transport.active_count() == 0
    with response_for(b"") as response:
        monkeypatch.setattr(GoProTransport, "_open_once", _const(response))
        with transport.open(limits.models_path, b""):
            assert transport.active_count() == 1
    assert transport.active_count() == 0


def test_ver016_body_response_and_slots(
    settings: tuple[GoProLimits, dict[str, object]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cap+1 отклоняется до отправки; переполнение ответа освобождает слот."""
    original, config = settings
    limits = replace(original, max_body_bytes=original.read_chunk_bytes, max_response_bytes=original.read_chunk_bytes)
    transport = transport_for(limits, config, monkeypatch)
    with pytest.raises(GoProUpstreamError) as rejected:
        with transport.open(limits.chat_path, b"x" * (limits.max_body_bytes + 1)):
            pytest.fail("oversized request reached upstream")
    assert rejected.value.mapping.status_code == 413 and transport.active_count() == 0
    with response_for(b"x" * (limits.max_response_bytes + 1)) as response:
        monkeypatch.setattr(GoProTransport, "_open_once", _const(response))
        observed = int()
        with pytest.raises(GoProUpstreamError) as overflow:
            with transport.open(limits.chat_path, b"{}") as opened:
                for piece in transport.chunks(opened):
                    observed += len(piece)
        assert overflow.value.mapping.code == "upstream_response_too_large" and observed <= limits.max_response_bytes
    assert transport.active_count() == 0
    _assert_slot_saturation(transport, limits, cast("int", config["max_concurrent"]), monkeypatch)


def test_ver017_sliding_idle_and_safety(settings: tuple[GoProLimits, dict[str, object]]) -> None:
    """Активные чанки переживают idle; внешний cap ограничивает slow-drip."""
    limits, config = settings
    idle = cast("float", config["idle_timeout_s"])
    now, timeouts = float(), list[float]()

    def read(size: int, timeout: float) -> bytes:
        nonlocal now
        assert size == limits.read_chunk_bytes
        timeouts.append(timeout)
        now += min(idle, timeout) / 2
        if limits.safety_cap_s - now < idle / limits.read_chunk_bytes:
            now = limits.safety_cap_s
        return b"x"

    chunks = iter_gopro_chunks(read, limits, idle_timeout_s=idle, clock=lambda: now)
    with pytest.raises(GoProUpstreamError) as stopped:
        while True:
            _ = next(chunks)
    assert stopped.value.mapping.code == "upstream_timeout"
    assert now > idle and timeouts[0] == timeouts[1] == idle and timeouts[-1] < idle

    def stalled(_size: int, timeout: float) -> bytes:
        assert timeout == idle
        raise TimeoutError("synthetic idle stall")

    with pytest.raises(GoProUpstreamError) as stalled_error:
        _ = next(iter_gopro_chunks(stalled, limits, idle_timeout_s=idle, clock=_const(0.0)))
    assert stalled_error.value.mapping.status_code == 504


def _facade_patches(attempt: Callable[..., None]) -> dict[str, object]:
    guard = SimpleNamespace(
        blocked=False, succeed=_const(None), release=_const(None),
        record_error=_const(None), record_exception=_const(None),
    )
    return {
        "route_order": _const(("gigachat-corp", "cloudru")), "_pin_effort": _identity,
        "prepare_post_body": _const(b"{}"), "get_route_cb": _const((None, None)),
        "_begin_retry_request": _const(None), "_retry_token": _const(True),
        "_eligible": _const(True), "_replay_gate": _const(True),
        "_credential_scope": _const("synthetic"),
        "_route_failover": _const(SimpleNamespace(opt_in=False)),
        "acquire_cb_guard": _const(guard), "resolve_provider": _const("fake"),
        "_attempt": attempt, "note_attempt_error": _const(None),
        "finalize_routes_exit": _const(None), "flush_terminal": _const(None),
    }


@pytest.mark.parametrize("failure", ["connect", "saturation"])
def test_ver019_facade_cloudru_failover(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Настоящий цикл фасада переводит pre-send отказ на cloudru fake."""
    attempts: list[str] = []
    route = SimpleNamespace(
        model_id="synthetic", model={"routing": {}},
        handler=SimpleNamespace(connection=None, _trace=SimpleNamespace(subagent_id=None)),
        host=SimpleNamespace(_client_gone=_const(False)),
    )
    routes = tuple(SimpleNamespace(backend=name) for name in ("gigachat-corp", "cloudru"))

    def attempt(_route: object, spec: object, _body: object, _attempt: object) -> None:
        backend: object = getattr(spec, "backend", None)
        assert isinstance(backend, str)
        attempts.append(backend)
        if backend == "gigachat-corp":
            raise PreSendTransientError("synthetic-" + failure)

    for name, value in _facade_patches(attempt).items():
        monkeypatch.setattr(facade, name, value)
    run = cast("Callable[[object, object, str, object], None]", getattr(facade, "_run_routes"))
    run(route, routes, "synthetic-seed", object())
    assert attempts == ["gigachat-corp", "cloudru"]
