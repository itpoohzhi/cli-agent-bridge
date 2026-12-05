"""Покрытие веток адаптера, HTTPS-транспорта, SSE-кодека и агрегатора GoPro."""

from __future__ import annotations

import errno
import io
import json
import logging
import socket
import ssl
from collections.abc import Mapping
from email.message import Message
from http import HTTPStatus
from http.client import HTTPSConnection, HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, OpenerDirector, ProxyHandler, Request

import pytest
import yaml

from adapters.gigachat_gopro_adapter import GigaChatGoProAdapter
from core.backend_adapter import PreSendTransientError
from core.gopro_codec_history import GoProRequestError, convert_messages
from core.gopro_codec_response import StreamResponseAggregator, build_nonstream_completion
from core.gopro_credentials import GoProCredentials
from core.gopro_errors import (
    GoProErrorMapping,
    GoProUpstreamError,
    map_upstream_status,
)
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_session import SESSION_CLASS_HEADER
from core.gopro_sse import GoProStreamTranscoder, SSEFrameParser
from core.gopro_token_manager import (
    GigaChatTokenManager, GoProTokenError, NoRedirectHandler,
    _SplitTimeoutHTTPSConnection, _SplitTimeoutHTTPSHandler, build_secure_opener,
)
from core.gopro_transport import GoProTransport
from core.passthrough_adapter_runtime import PassthroughRouteRefusal
from core.url_origin_policy import base_url_allowed

_HOST = "https://gigachat.sberdevices.ru"
_ALLOW: list[Mapping[str, object]] = [
    {"scheme": "https", "host": "gigachat.sberdevices.ru", "port": 443, "path_prefix": "/"}
]


def _map(val: object) -> Mapping[str, object]:
    assert isinstance(val, Mapping)
    return cast("Mapping[str, object]", val)


class _Sink:
    def __init__(self, *, presend: bool = False, gone: bool = False) -> None:
        self.accepts_presend_errors: bool = presend
        self._gone: bool = gone
        self.status: int = 0
        self.headers: list[tuple[str, str]] = []
        self.body: bytearray = bytearray()

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status, self.headers = status, list(headers)

    def write(self, data: bytes) -> None:
        self.body.extend(data)

    def client_gone(self) -> bool:
        return self._gone


class _StaticToken:
    def __init__(self, tok: str = "tok-1", *, fail: bool = False) -> None:
        self.tok, self.fail, self.calls, self.invalidated = tok, fail, 0, 0

    def get_token(self) -> str:
        self.calls += 1
        if self.fail:
            raise GoProTokenError("down")
        return f"{self.tok}-{self.calls}"

    def invalidate_if_matches(self, token: str) -> bool:
        self.invalidated += 1
        return bool(token)


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200, hdrs: dict[str, str] | None = None) -> None:
        super().__init__(data)
        self.status: int = status
        self._hdrs: dict[str, str] = hdrs or {}
        self.fp: object = None

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._hdrs.get(name, default)


@pytest.fixture
def limits() -> GoProLimits:
    root = Path(__file__).resolve().parents[2]
    d = _map(cast("object", json.loads((root / "adapters/gigachat_gopro_defaults.json").read_text("utf-8"))))
    m = _map(cast("object", yaml.safe_load((root / "providers.d/gigachat-corp.yaml").read_text("utf-8"))))
    return load_gopro_limits({**d, **_map(_map(m["transport"])["bridge"])})


def _catalog(backend_id: str = "gigachat-corp") -> dict[str, object]:
    return {
        "models": {
            "gigachat-4-708b-a41": {
                "backend": backend_id,
                "upstream_model": "GigaChat-4-708B-A41B",
                "routing": {"routes": [{"backend": backend_id, "upstream_model": "GigaChat-4-708B-A41B"}]},
            },
            "broken-model": {"backend": backend_id, "upstream_model": 123},
        }
    }


def test_adapter_manifest_preflight_and_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Манифест загружается по id; preflight, validate_endpoint, active_count и shutdown работают."""
    env_file = tmp_path / "corp.env"
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, _catalog)
    assert adapter.validate_client_token("any") is False and adapter.active_count() == 0
    assert adapter.is_healthy() is False
    with pytest.raises(ValueError, match="gopro_endpoint_not_ready"):
        adapter.validate_endpoint()
    env_file.write_text(
        f"GIGACHAT_CORP_PROD_URL={_HOST}\nGIGACHAT_CORP_USER=u1\nGIGACHAT_CORP_PROD_PASS=k1\n", encoding="utf-8"
    )
    assert adapter.is_healthy() is True
    assert adapter._get_transport() is adapter._get_transport()
    assert adapter.active_count() == 0
    adapter.shutdown()
    with pytest.raises(ValueError, match="gopro_manifest_unavailable"):
        _ = GigaChatGoProAdapter("custom", {"base_url": _HOST, "safety_cap_s": limits.safety_cap_s}, _catalog)


def test_adapter_errors_streaming_and_client_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Адаптер корректно маппит ошибки (Session/Request/PreSend/Failover/SSE) и client_gone."""
    env_file = tmp_path / "corp.env"
    env_file.write_text(f"GIGACHAT_CORP_PROD_URL={_HOST}\nGIGACHAT_CORP_USER=u1\nGIGACHAT_CORP_PROD_PASS=k1\n", "utf-8")
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST, "zero_canon_attested": False}, _catalog)
    s_zc = _Sink()
    adapter.handle(request={"model": "gigachat-4-708b-a41", "messages": [{"role": "user", "content": "x"}]}, headers={"X-Review-Profile": "Zero-Canon"}, sink=s_zc)
    assert s_zc.status == 400 and "invalid_request" in s_zc.body.decode()
    s_bad = _Sink()
    adapter.handle(request={"model": "broken-model", "messages": [{"role": "user", "content": "x"}]}, headers={}, sink=s_bad)
    assert s_bad.status == 502
    s_pre = _Sink(presend=False)
    monkeypatch.setattr(adapter, "_run_exchange", lambda *_a: (_ for _ in ()).throw(PreSendTransientError("down", status_code=503)))
    adapter.handle(request={"model": "gigachat-4-708b-a41", "messages": []}, headers={}, sink=s_pre)
    assert s_pre.status == 503
    with pytest.raises(PreSendTransientError):
        adapter.handle(request={"model": "gigachat-4-708b-a41", "messages": []}, headers={}, sink=_Sink(presend=True))
    failover = GoProErrorMapping(503, "upstream_unavailable", "server_error", "busy", True, True)
    monkeypatch.setattr(adapter, "_run_exchange", lambda *_a: (_ for _ in ()).throw(GoProUpstreamError(failover)))
    with pytest.raises(PassthroughRouteRefusal):
        adapter.handle(request={"model": "gigachat-4-708b-a41", "messages": []}, headers={}, sink=_Sink(presend=True))
    s_mid = _Sink()

    def _mid_fail(_s: object, _b: object, _h: object, st: list[object]) -> None:
        st[0] = True
        raise GoProUpstreamError(failover)

    monkeypatch.setattr(adapter, "_run_exchange", _mid_fail)
    adapter.handle(request={"model": "gigachat-4-708b-a41", "messages": []}, headers={}, sink=s_mid)
    assert b"upstream_unavailable" in s_mid.body


def test_adapter_stream_and_client_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Стриминг ставит text/event-stream и модель; client_gone прекращает чтение."""
    env_file = tmp_path / "corp.env"
    env_file.write_text(f"GIGACHAT_CORP_PROD_URL={_HOST}\nGIGACHAT_CORP_USER=u1\nGIGACHAT_CORP_PROD_PASS=k1\n", "utf-8")
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, _catalog)
    chunk = b'event: response.message.delta\ndata: {"delta":{"content":"Hi"}}\n\nevent: response.completed\ndata: {"finish_reason":"stop"}\n\n'

    class _FakeTr:
        def open(self, *_a: object, **_k: object) -> _Resp:
            return _Resp(chunk)

        def chunks(self, _r: object) -> list[bytes]:
            return [chunk]

    monkeypatch.setattr(adapter, "_get_transport", lambda: _FakeTr())
    s_ok = _Sink()
    adapter.handle(request={"model": "gigachat-4-708b-a41", "stream": True, "messages": [{"role": "user", "content": "q"}]}, headers={}, sink=s_ok)
    assert s_ok.status == 200 and ("Content-Type", "text/event-stream") in s_ok.headers
    assert (SESSION_CLASS_HEADER, "pfx") in s_ok.headers and b"gigachat-4-708b-a41" in s_ok.body
    s_gone = _Sink(gone=True)
    adapter.handle(request={"model": "gigachat-4-708b-a41", "stream": True, "messages": [{"role": "user", "content": "q"}]}, headers={}, sink=s_gone)
    assert s_gone.status == 0


@pytest.mark.parametrize("value", [0, -1.0, float("nan"), float("inf"), True])
def test_headers_timeout_invalid(value: float) -> None:
    with pytest.raises(ValueError, match="^gopro_headers_timeout_invalid$"):
        _ = build_secure_opener(headers_timeout_s=value)


def test_secure_opener_timeouts(limits: GoProLimits, monkeypatch: pytest.MonkeyPatch) -> None:
    contexts: list[ssl.SSLContext] = []
    original = ssl.create_default_context

    def context(*, cafile: str | None = None) -> ssl.SSLContext:
        result = original(cafile=cafile)
        contexts.append(result)
        return result

    monkeypatch.setattr(ssl, "create_default_context", context)
    opener = build_secure_opener(headers_timeout_s=limits.token_timeout_s)
    handle_open_attr, handlers_attr, proxies_attr = "handle_open", "handlers", "proxies"
    handle_open = cast("dict[str, object]", getattr(opener, handle_open_attr))
    handlers = cast("list[object]", getattr(opener, handlers_attr))
    assert isinstance(handle_open["http"], list)
    assert not any(isinstance(h, ProxyHandler) and cast("dict[str, str]", getattr(h, proxies_attr)) for h in handlers)
    assert any(isinstance(h, NoRedirectHandler) for h in handlers)
    handler = next(h for h in handlers if isinstance(h, _SplitTimeoutHTTPSHandler))
    tunnel_req = Request("https://unused.invalid/v1/chat/completions")
    setattr(tunnel_req, "_tunnel_host", "proxy.invalid:443")

    def forbidden_open(*_args: object, **_kwargs: object) -> HTTPResponse:
        pytest.fail("do_open must not be called for a tunnel request")

    monkeypatch.setattr(handler, "do_open", forbidden_open)
    with pytest.raises(URLError, match="Tunnel connection not supported"):
        _ = handler.https_open(tunnel_req)
    assert contexts[0].verify_mode == ssl.CERT_REQUIRED and contexts[0].check_hostname
    default_handlers = cast("list[object]", getattr(build_secure_opener(), handlers_attr))
    assert any(type(h) is HTTPSHandler for h in default_handlers)
    events: list[object] = []
    connection = _SplitTimeoutHTTPSConnection(
        "unused.invalid", timeout=limits.connect_timeout_s,
    )
    monkeypatch.setattr(connection, "_headers_timeout_s", limits.token_timeout_s)
    response = cast("HTTPResponse", cast("object", _Resp(b"")))

    with socket.socket() as sock:
        sock.settimeout(limits.connect_timeout_s)
        monkeypatch.setattr(connection, "sock", sock)

        def getresponse(_self: HTTPSConnection) -> HTTPResponse:
            assert sock.gettimeout() == limits.token_timeout_s
            events.append(response)
            return response

        monkeypatch.setattr(HTTPSConnection, "getresponse", getresponse)
        assert connection.timeout == limits.connect_timeout_s
        assert connection.getresponse() is response
        assert sock.gettimeout() == limits.connect_timeout_s
    assert events == [response]


def test_split_timeout_getresponse_closed_socket_does_not_mask_errors(
    limits: GoProLimits, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import cast

    from core.gopro_token_manager import _SplitTimeoutHTTPSConnection

    response = cast("HTTPResponse", object())

    def exercise(close_connection: bool, error: str | None) -> None:
        connection = _SplitTimeoutHTTPSConnection(
            "unused.invalid", timeout=limits.connect_timeout_s
        )
        connection._headers_timeout_s = limits.token_timeout_s
        with socket.socket() as sock:
            sock.settimeout(limits.connect_timeout_s)
            monkeypatch.setattr(connection, "sock", sock)

            def getresponse(self: HTTPSConnection) -> HTTPResponse:
                if close_connection:
                    self.close()
                else:
                    sock.close()
                if error is not None:
                    raise ConnectionResetError(errno.ECONNRESET, error)
                return response

            monkeypatch.setattr(HTTPSConnection, "getresponse", getresponse)
            if error is None:
                assert connection.getresponse() is response
            else:
                with pytest.raises(ConnectionResetError) as caught:
                    _ = connection.getresponse()
                assert caught.value.errno == errno.ECONNRESET
                assert caught.value.strerror == error

    exercise(close_connection=True, error="reset")
    exercise(close_connection=True, error=None)
    exercise(close_connection=False, error="closed-fd")


def test_gopro_real_ssot_timeouts() -> None:
    root = Path(__file__).resolve().parents[2]
    defaults = _map(cast("object", json.loads(
        (root / "adapters/gigachat_gopro_defaults.json").read_text("utf-8")
    )))
    manifest = _map(cast("object", yaml.safe_load(
        (root / "providers.d/gigachat-corp.yaml").read_text("utf-8")
    )))
    bridge = _map(_map(manifest["transport"])["bridge"])
    assert defaults["connect_timeout_s"] == 10
    assert bridge["idle_timeout_s"] == 600.0
    assert bridge["safety_cap_s"] == 1800.0
    limits = load_gopro_limits({**defaults, **bridge})
    idle_timeout_s = cast("float", bridge["idle_timeout_s"])
    assert 0 < idle_timeout_s <= limits.safety_cap_s
    transport = GoProTransport(
        GoProCredentials("prod", _HOST, "u", "k"), limits, _ALLOW,
        max_concurrent=1, idle_timeout_s=idle_timeout_s,
    )
    opener_attr, handlers_attr = "_opener", "handlers"
    opener = cast("OpenerDirector", getattr(transport, opener_attr))
    handlers = cast("list[object]", getattr(opener, handlers_attr))
    handler = next(h for h in handlers if isinstance(h, _SplitTimeoutHTTPSHandler))
    connection_attr, timeout_attr = "_connection_cls", "_headers_timeout_s"
    connection_cls = cast("type[HTTPSConnection]", getattr(handler, connection_attr))
    assert cast("float", getattr(connection_cls, timeout_attr)) == 600.0


def test_transport_guards_and_path_allowlist(limits: GoProLimits) -> None:
    """Транспорт валидирует max_concurrent, allowlist origin и разрешённые пути."""
    creds = GoProCredentials("prod", _HOST, "u", "k")
    with pytest.raises(ValueError, match="gopro_max_concurrent_invalid"):
        _ = GoProTransport(creds, limits, _ALLOW, max_concurrent=0, idle_timeout_s=limits.token_timeout_s)
    with pytest.raises(ValueError, match="gopro_origin_denied"):
        _ = GoProTransport(GoProCredentials("prod", "https://evil.example.com", "u", "k"), limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s)
    tok_mgr = cast("GigaChatTokenManager", cast("object", _StaticToken()))
    tr = GoProTransport(creds, limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s, token_manager=tok_mgr)
    with pytest.raises(ValueError, match="gopro_path_denied"):
        with tr.open("/v1/other", b"{}"):
            pass


def test_transport_open_refresh_and_errors(limits: GoProLimits, monkeypatch: pytest.MonkeyPatch) -> None:
    """Транспорт выполняет 401 refresh и маппит 500, redirect и URLError."""
    tok = _StaticToken()
    tok_mgr = cast("GigaChatTokenManager", cast("object", tok))
    tr = GoProTransport(GoProCredentials("prod", _HOST, "u", "k"), limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s, token_manager=tok_mgr)
    seq: list[object] = [
        HTTPError(_HOST + limits.chat_path, 401, "unauth", Message(), io.BytesIO(b"")),
        _Resp(b"ok", 200, {"X-Request-ID": "other"}),
        HTTPError(_HOST + limits.chat_path, 500, "err", Message(), io.BytesIO(b"")),
        GoProTokenError("redir"),
        URLError("offline"),
    ]

    def _open(_self: OpenerDirector, _req: object, timeout: float = 0.0) -> _Resp:
        _ = timeout
        nxt = seq.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return cast("_Resp", nxt)

    monkeypatch.setattr(OpenerDirector, "open", _open)
    with tr.open(limits.chat_path, b"{}", request_id="r1", session_id="s1") as resp:
        assert resp.status == 200 and tok.invalidated == 1
    with pytest.raises(GoProUpstreamError) as e500:
        with tr.open(limits.models_path, b""):
            pass
    assert e500.value.mapping.status_code == 502
    with pytest.raises(GoProUpstreamError) as eredir:
        with tr.open(limits.chat_path, b"{}"):
            pass
    assert eredir.value.mapping.code == "upstream_invalid_response"
    with pytest.raises(PreSendTransientError):
        with tr.open(limits.chat_path, b"{}"):
            pass
    assert tr.active_count() == 0


def test_transport_http_error_logs_redacted_detail(
    limits: GoProLimits, caplog: pytest.LogCaptureFixture
) -> None:
    """HTTP 422 читает тело до SSOT-лимита и скрывает секреты в логе и маппинге."""
    reason = "Function calls count does not match function results count"
    raw = (
        '{"status":422,"message":"' + reason
        + '; client_secret=client-secret-value; Authorization: Bearer private-token"}'
    ).encode("utf-8")
    creds = GoProCredentials("prod", _HOST, "client-id-value", "client-secret-value")
    token = cast("GigaChatTokenManager", cast("object", _StaticToken("private-token")))
    transport = GoProTransport(
        creds, limits, _ALLOW, max_concurrent=1,
        idle_timeout_s=limits.token_timeout_s, token_manager=token,
    )
    error = HTTPError(
        _HOST + limits.chat_path,
        int(HTTPStatus.UNPROCESSABLE_ENTITY),
        "Unprocessable Entity",
        Message(),
        io.BytesIO(raw),
    )
    caplog.set_level(logging.WARNING)
    with pytest.raises(GoProUpstreamError) as caught:
        transport._raise_http(error)
    mapping = caught.value.mapping
    assert mapping.status_code == int(HTTPStatus.UNPROCESSABLE_ENTITY)
    assert mapping.code == "invalid_request_error"
    assert mapping.retryable is False and mapping.failover is False
    assert reason in mapping.message
    assert '"status":422' not in mapping.message
    assert "client-id-value" not in mapping.message
    assert "client-secret-value" not in mapping.message
    assert "private-token" not in mapping.message
    assert "gopro_upstream_http_error" in caplog.text
    assert reason in caplog.text
    assert "client-id-value" not in caplog.text
    assert "client-secret-value" not in caplog.text
    assert "private-token" not in caplog.text


def test_adapter_returns_422_without_presend_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limits: GoProLimits
) -> None:
    """Не retryable/failover 422 доходит до клиента даже при presend sink."""
    reason = "Function calls count does not match function results count"
    env_file = tmp_path / "corp.env"
    env_file.write_text(
        f"GIGACHAT_CORP_PROD_URL={_HOST}\nGIGACHAT_CORP_USER=u1\nGIGACHAT_CORP_PROD_PASS=k1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(limits.env_file_env, str(env_file))
    adapter = GigaChatGoProAdapter("gigachat-corp", {"base_url": _HOST}, _catalog)
    mapping = map_upstream_status(int(HTTPStatus.UNPROCESSABLE_ENTITY), detail=reason)
    monkeypatch.setattr(
        adapter,
        "_run_exchange",
        lambda *_a: (_ for _ in ()).throw(GoProUpstreamError(mapping)),
    )
    sink = _Sink(presend=True)
    adapter.handle(
        request={
            "model": "gigachat-4-708b-a41",
            "messages": [{"role": "user", "content": "q"}],
        },
        headers={},
        sink=sink,
    )
    assert sink.status == int(HTTPStatus.UNPROCESSABLE_ENTITY)
    assert reason in sink.body.decode("utf-8")


def test_transport_chunks_and_codec_edges(limits: GoProLimits, monkeypatch: pytest.MonkeyPatch) -> None:
    """chunks проверяет сокет/лимит байт; SSE, aggregator, history, origin и token-edges."""
    s1, s2 = socket.socketpair()
    try:
        resp = _Resp(b"abc")
        resp.fp = SimpleNamespace(raw=SimpleNamespace(_sock=s1))
        setattr(resp, "read1", lambda _n: resp.read(_n))
        tr = GoProTransport(GoProCredentials("prod", _HOST, "u", "k"), limits, _ALLOW, max_concurrent=1, idle_timeout_s=limits.token_timeout_s)
        assert b"".join(tr.chunks(cast("HTTPResponse", cast("object", resp)))) == b"abc"
        bad_resp = _Resp(b"x")
        with pytest.raises(GoProUpstreamError):
            _ = list(tr.chunks(cast("HTTPResponse", cast("object", bad_resp))))
    finally:
        s1.close()
        s2.close()
    p = SSEFrameParser()
    assert p.feed(b"event\ndata:no-space\n\n")[0].data == "no-space"
    codec = GoProStreamTranscoder("m")
    f_msg = codec.feed(b'event: response.message.delta\ndata: {"message":{"reasoning":"r","tool_calls":[{"id":"c1","function":{"name":"f","arguments":null}}]}}\n\n')
    assert "reasoning_content" in f_msg[0] and '"arguments": ""' in f_msg[0]
    assert codec.feed(b"data: [DONE]\n\n") == ["data: [DONE]\n\n"]
    assert codec.finish() == []
    agg = StreamResponseAggregator("m", limits=limits)
    with pytest.raises(GoProUpstreamError) as ec:
        agg.feed({"error": {"code": "response_filter"}})
    assert ec.value.mapping.code == "upstream_response_filter"
    with pytest.raises(GoProUpstreamError):
        _ = agg.finish()
    with pytest.raises(GoProUpstreamError):
        _ = build_nonstream_completion("bad", "m")
    assert convert_messages([{"role": "assistant", "content": "hi"}]) == [{"role": "assistant", "content": [{"type": "text", "text": "hi"}]}]
    with pytest.raises(GoProRequestError) as eh:
        _ = convert_messages(["bad"])
    assert eh.value.status == HTTPStatus.BAD_REQUEST
    assert base_url_allowed("passthrough", "http://127.0.0.1:9000/v1", remote_https_allowed=False) is True
    monkeypatch.setattr(OpenerDirector, "open", lambda _s, _r, timeout=0.0: _Resp(b'{"tok":"  ","exp":9999999999}'))
    with pytest.raises(GoProTokenError, match="gopro_token_missing_tok"):
        _ = GigaChatTokenManager(GoProCredentials("prod", _HOST, "u", "k"), limits).get_token()
