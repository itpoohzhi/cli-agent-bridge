"""Сквозной HTTP-шов OpenAI: настоящий транспорт и token manager, локальный upstream."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from http.client import HTTPResponse
from pathlib import Path
from typing import cast, override
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, OpenerDirector, ProxyHandler, Request, build_opener

import pytest

from adapters import ADAPTER_KINDS
from adapters.gigachat_gopro_openai_adapter import GigaChatGoProOpenAIAdapter
from core import gopro_token_manager, gopro_transport
from core.backend_adapter import AllowEntry, backend_entry_error
from core.gopro_limits import GoProLimits
from core.gopro_session import derive_session
from core.gopro_token_manager import NoRedirectHandler
from core.url_origin_policy import base_url_allowed
from core.zero_canon_http import filter_zero_canon_providers
from tests.gopro.fake_upstream import FakeUpstream
from tests.gopro.test_gopro_integration import Sink
from tests.gopro.test_gopro_openai_adapter import BODY, ROOT, TOOL, limits, mapping

__all__ = ["limits"]
HOST = "https://gigachat.sberdevices.ru"
MODEL = "gigachat-4-708b-a41-openai"
BACKEND = "gigachat-corp-openai"
KIND = "gigachat_gopro_openai"


class LocalHTTPS(HTTPSHandler):
    """Меняет только соединение: production origin проверяется настоящим кодом."""

    def __init__(self, upstream: FakeUpstream, stack: ExitStack) -> None:
        super().__init__()
        self.upstream: FakeUpstream = upstream
        self.stack: ExitStack = stack

    @override
    def https_open(self, request: Request) -> HTTPResponse:
        assert request.full_url.startswith(HOST)
        client, server = socket.socketpair()
        client.settimeout(self.upstream.limits.token_timeout_s)
        server.settimeout(self.upstream.limits.token_timeout_s)
        _ = self.stack.callback(client.close)
        thread = threading.Thread(target=self.upstream.serve_connection, args=(server,), daemon=True)
        thread.start()
        _ = self.stack.callback(thread.join, self.upstream.limits.token_timeout_s)
        headers = dict(request.header_items())
        data = request.data or b""
        assert isinstance(data, bytes)
        headers["Content-Length"] = str(len(data))
        head = request.get_method() + " " + urlsplit(request.full_url).path + " HTTP/1.1\r\n"
        head += "".join(k + ": " + v + "\r\n" for k, v in headers.items())
        client.sendall(head.encode() + b"\r\n" + data)
        response = HTTPResponse(client)
        _ = self.stack.callback(response.close)
        response.begin()
        response.url = request.full_url
        return response


@dataclass(frozen=True)
class Exchange:
    """Типизированный комплект сквозного теста."""

    adapter: GigaChatGoProOpenAIAdapter
    upstream: FakeUpstream
    limits: GoProLimits


def catalog() -> dict[str, object]:
    return {"models": {MODEL: {"id": MODEL, "backend": BACKEND, "upstream_model": "GigaChat-4-708B-A41B"}}}


@pytest.fixture
def exchange(limits: GoProLimits, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Exchange]:
    """Подменяет DNS/TLS-шов, оставляя проверки origin, Bearer и сессий реальными."""
    env_file = tmp_path / "private.env"
    _ = env_file.write_text(f"GIGACHAT_CORP_PROD_URL={HOST}\nGIGACHAT_CORP_USER=u\nGIGACHAT_CORP_PROD_PASS=p\n")
    env_file.chmod(0o600)
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    upstream = FakeUpstream(limits)
    with ExitStack() as stack:
        def opener(_ca: str | None = None, **_kwargs: object) -> OpenerDirector:
            return build_opener(ProxyHandler({}), NoRedirectHandler(), LocalHTTPS(upstream, stack))
        monkeypatch.setattr(gopro_token_manager, "build_secure_opener", opener)
        monkeypatch.setattr(gopro_transport, "build_secure_opener", opener)
        adapter = GigaChatGoProOpenAIAdapter(BACKEND, {"base_url": HOST}, catalog)
        yield Exchange(adapter, upstream, limits)
        assert adapter.active_count() == 0


def frames(delta: Mapping[str, object], finish: str = "stop") -> tuple[bytes, ...]:
    """OpenAI data-only SSE с usage в том же чанке, что finish_reason."""
    return (
        FakeUpstream.frame("message", {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta}]}).removeprefix(b"event: message\n"),
        FakeUpstream.frame("message", {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                                     "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}).removeprefix(b"event: message\n"),
        b"data: [DONE]\n\n",
    )


def handle(exchange: Exchange, *, stream: bool, extra: Mapping[str, object] | None = None) -> Sink:
    """Вызывает настоящий адаптер с внешними заголовками-канарейками."""
    sink = Sink()
    sink.accepts_presend_errors = False
    body = BODY | {"model": MODEL, "stream": stream, "stream_options": {"include_usage": True}} | dict(extra or {})
    exchange.adapter.handle(request=body, headers={"X-Session-ID": "session", "X-Request-ID": "req-1",
                                                 "Authorization": "Bearer client-canary", "X-Review-Profile": "Zero-Canon"}, sink=sink)
    return sink


@pytest.mark.parametrize("stream", [False, True])
def test_exchange_reasoning_usage_and_auth(exchange: Exchange, stream: bool) -> None:
    exchange.upstream.faults.frames = frames({"role": "assistant", "reasoning": "Думаю", "content": "Ответ"})
    sink = handle(exchange, stream=stream)
    assert sink.status == 200
    if stream:
        text = sink.body.decode()
        assert '"reasoning_content": "Думаю"' in text and '"total_tokens": 18' in text
        assert text.count("data: [DONE]") == 1
    else:
        result = mapping(cast("object", json.loads(sink.body)))
        choice = mapping(cast("list[object]", result["choices"])[0])
        assert mapping(choice["message"])["reasoning_content"] == "Думаю"
        assert mapping(result["usage"])["total_tokens"] == 18
    token, chat = exchange.upstream.requests
    assert token.path == exchange.limits.token_path and token.method == "POST"
    assert token.headers["Authorization"].startswith("Basic ")
    assert chat.path == exchange.limits.openai_chat_path and chat.headers["Authorization"] == "Bearer " + exchange.upstream.token
    headers = {k.lower(): v for k, v in chat.headers.items()}
    assert headers["x-request-id"] == "req-1" and headers["x-session-id"].startswith("bridge-zc-")
    assert all(k.lower() != "x-review-profile" for k in chat.headers)
    assert b"client-canary" not in chat.body


def test_tool_two_turn_and_401_refresh(exchange: Exchange) -> None:
    calls: list[object] = [{"index": 0, "id": "call-1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    exchange.upstream.faults.frames = frames({"tool_calls": calls, "reasoning": "tool-think"}, "tool_calls")
    first = handle(exchange, stream=False, extra={"tools": [TOOL]})
    result = mapping(cast("object", json.loads(first.body)))
    choice = mapping(cast("list[object]", result["choices"])[0])
    assert choice["finish_reason"] == "tool_calls"
    assistant = mapping(choice["message"])
    assert assistant["reasoning_content"] == "tool-think"
    history = [*cast("list[object]", BODY["messages"]), assistant, {"role": "tool", "tool_call_id": "call-1", "content": "ok"}]
    exchange.upstream.faults.unauthorized_remaining = 1
    exchange.upstream.faults.frames = frames({"content": "Done"})
    second = handle(exchange, stream=False, extra={"messages": history, "tools": [TOOL]})
    assert second.status == 200
    requests = exchange.upstream.requests
    assert [r.path for r in requests] == [exchange.limits.token_path, exchange.limits.openai_chat_path,
                                         exchange.limits.openai_chat_path, exchange.limits.token_path, exchange.limits.openai_chat_path]
    wire = mapping(cast("object", json.loads(requests[-1].body)))
    assert wire["messages"] == history and "tool_state_id" not in wire and "tools_state_id" not in wire


@pytest.mark.parametrize("stream", [False, True])
def test_response_filter_fail_closed(exchange: Exchange, stream: bool) -> None:
    exchange.upstream.faults.frames = frames({"content": "forbidden"}, "response_filter")[1:]
    sink = handle(exchange, stream=stream)
    assert sink.status == (200 if stream else 502) and b"response_filter" in sink.body
    assert b'"finish_reason": "stop"' not in sink.body
    assert b"forbidden" not in sink.body


@pytest.mark.parametrize("constraints", [False, True])
def test_registry_and_backend_security(constraints: bool) -> None:
    assert ADAPTER_KINDS[KIND] is GigaChatGoProOpenAIAdapter
    fleet = mapping(cast("object", json.loads((ROOT / "fleet.json").read_text())))
    entry = mapping(mapping(fleet["backends"])[BACKEND])
    assert entry["kind"] == KIND and "options" not in entry
    assert backend_entry_error(BACKEND, entry, ADAPTER_KINDS, constraints_enabled=constraints) == ""
    for url in ("http://gigachat.sberdevices.ru", "https://user:pass@gigachat.sberdevices.ru", HOST + "?secret=x"):
        assert not base_url_allowed(KIND, url, remote_https_allowed=True)
    model = next(mapping(m) for m in cast("list[object]", fleet["models"]) if mapping(m)["id"] == MODEL)
    assert model["efforts"] == ["off", "low", "medium", "high"]
    sidecar = mapping(cast("object", json.loads((ROOT / "catalog.lock.json").read_text())))
    assert mapping(mapping(sidecar["models"])[MODEL])["quota_group"] == "gigachat-corp"
    assert mapping(mapping(sidecar["providers"])[BACKEND])["quota_group"] == "gigachat-corp"
    allow = {BACKEND: [AllowEntry("https", "gigachat.sberdevices.ru", 443, "/")]}
    assert backend_entry_error(BACKEND, entry, ADAPTER_KINDS, constraints_enabled=constraints, allowlist=allow) == ""


@pytest.mark.parametrize("url,allowed", [(HOST, True), ("http://gigachat.sberdevices.ru", False), (HOST + "#fragment", False)])
def test_zero_canon_origin(url: str, allowed: bool) -> None:
    providers = [{"backend": BACKEND, "kind": KIND, "base_url": url, "zero_canon_attested": True}]
    assert bool(filter_zero_canon_providers(providers)) is allowed


def test_session_ids_derive_in_shared_layer(limits: GoProLimits) -> None:
    session = derive_session({"X-Session-ID": "same", "X-Request-ID": "req"}, BODY, MODEL, limits, zero_canon=False)
    assert session.request_id == "req" and session.session_id.startswith("bridge-x-")


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("endpoint", ["token_path", "models_path", "chat_path", "openai_chat_path"])
def test_redirect_handler_blocks_every_endpoint(limits: GoProLimits, status: int, endpoint: str) -> None:
    """Настоящий urllib HTTPErrorProcessor не выпускает Basic/Bearer на redirect origin."""
    from http import HTTPStatus
    from core.gopro_token_manager import GoProTokenError

    source = FakeUpstream(limits)
    source.faults.redirect_status = HTTPStatus(status)
    source.faults.redirect_url = "https://redirect.invalid/leak"
    path = cast("str", getattr(limits, endpoint))
    auth = "Basic redirect-canary" if endpoint == "token_path" else "Bearer redirect-canary"
    request = Request(HOST + path, data=None if endpoint == "models_path" else b"{}", headers={"Authorization": auth})
    with ExitStack() as stack:
        opener = build_opener(ProxyHandler({}), NoRedirectHandler(), LocalHTTPS(source, stack))
        with pytest.raises(GoProTokenError, match=f"gopro_redirect_forbidden_{status}"):
            _ = cast("object", opener.open(request, timeout=limits.connect_timeout_s))
    assert len(source.requests) == 1 and source.requests[0].headers["Authorization"] == auth
