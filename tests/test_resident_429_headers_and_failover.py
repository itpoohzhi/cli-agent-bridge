from __future__ import annotations

import http.client
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from adapters.passthrough_adapter import PassthroughAdapter  # noqa: E402
from core import passthrough_facade as facade  # noqa: E402
from core.backend_adapter import StreamSink, TurnContext, TurnResult  # noqa: E402
from core.backend_routing_models import Transcript, TranscriptItem  # noqa: E402
from core.resident_failover import cli_resident_refusal, handle_json_resident_error, send_json_with_headers  # noqa: E402
from core.resident_identity import IdentityInputs, resolve_resident_identity  # noqa: E402
from core.resident_turn_envelope import ResidentTurnEnvelope  # noqa: E402
from core.route_health_policy import RetryBudgetConfig  # noqa: E402
from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate  # noqa: E402
from core.stdio_resident.codex_driver import CodexAppServerV2Driver  # noqa: E402
from core.stdio_resident.config import StdioPoolConfig  # noqa: E402
from core.stdio_resident.process_pool import ResidentProcessPool  # noqa: E402
from core.stdio_resident.resident_runtime import ResidentBridgeRuntime, ResidentTurnOptions  # noqa: E402
from core.stdio_resident.turn_error_sse import ResidentTurnError, build_turn_error  # noqa: E402
from tests.test_resident_precommit_failover import (  # noqa: E402
    HUB_KEY,
    MODEL_ID,
    _FakeClaudeAdapter,
    _Registry,
    _catalog,
)
from tests.transport_wire_support import RecordingUpstream, RunningHTTPServer  # noqa: E402

STUB_SLEEP_S = 30.0
IDLE_TIMEOUT_S = 180.0
_SECRET = b"0123456789abcdef0123456789abcdef"


def _error(*, live_sent: int = 0, quota: bool = True) -> ResidentTurnError:
    if quota:
        marker = "[res429 info=usage_limit_exceeded http=429 q=1 retry_after=12 ev=wire]"
        msg = f"resident_protocol_failed: quota {marker}"
    else:
        marker = "[res429 info=rate_limit_exceeded http=429 q=0 retry_after=12 ev=wire]"
        msg = f"resident_protocol_failed: rate limit {marker}"
    return ResidentTurnError(build_turn_error(RuntimeError(msg), live_sent=live_sent))


def _error_without_headers() -> ResidentTurnError:
    return ResidentTurnError(build_turn_error(RuntimeError("resident_protocol_failed: ordinary failure")))


class _Lease:
    def record_failure(self, _exc: BaseException) -> None:
        return None


class _FakeHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, object]]] = []
        self._headers_already_sent = False
        self._client_write_dead = False
        self._response_status = 0

    def _send(self, code: int, payload: dict[str, object], /) -> None:
        self.calls.append((code, payload))


class _HeaderCapturingHandler:
    def __init__(self) -> None:
        self.extra_headers: dict[str, str] | None = None
        self._headers_already_sent = False
        self._client_write_dead = False
        self._response_status = 0

    def _send(self, _code: int, _payload: dict[str, object], /, *, extra_headers: dict[str, str] | None = None) -> None:
        self.extra_headers = extra_headers


def test_ac06_refusal_headers_are_safe_and_not_duplicated() -> None:
    exc = _error()
    exc.response.headers.update({"Content-Type": "text/plain", "X-Inject": "ok\r\nX-Evil: 1"})
    refusal = cli_resident_refusal(exc)
    assert refusal.status_code == 429
    assert refusal.response_headers == (("Content-Type", "application/json"), ("Retry-After", "12"))


def test_ac06_json_and_sse_handlers_support_both_send_signatures() -> None:
    plain_json = _FakeHandler()
    assert send_json_with_headers(plain_json, 502, {"error": "x"}, {}) is None
    handle_json_resident_error(plain_json, _Lease(), _error_without_headers(), lambda _text: None)
    assert len(plain_json.calls) == 2
    capturing = _HeaderCapturingHandler()
    handle_json_resident_error(capturing, _Lease(), _error(), lambda _text: None)
    assert capturing.extra_headers == {"Retry-After": "12"}
    plain_sse = _FakeHandler()
    gate_plain = ZeroCanonSseHeaderGate(plain_sse, {}, None, (), ("", None), True)
    assert gate_plain.handle_pre_stream_error(_error_without_headers(), _Lease()) is True
    assert len(plain_sse.calls) == 1
    cap_sse = _HeaderCapturingHandler()
    gate_cap = ZeroCanonSseHeaderGate(cap_sse, {}, None, (), ("", None), True)
    assert gate_cap.handle_pre_stream_error(_error(), _Lease()) is True
    assert cap_sse.extra_headers == {"Retry-After": "12"}


@pytest.fixture(autouse=True)
def _isolated_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "BRIDGE_TRANSPORT_ROUTING_ENABLED": "true", "BRIDGE_TRANSPORT_TEST_SEED_ENABLED": "false",
        "BRIDGE_ROUTING_WEIGHTS_ENABLED": "false", "BRIDGE_NONSTREAM_VIA_STREAM_ENABLED": "false",
        "BRIDGE_CONNECTION_POOLING_ENABLED": "false", "BRIDGE_PASSTHROUGH_PRESEND_MAX_RETRIES": "1",
        "BRIDGE_PASSTHROUGH_PRESEND_RETRY_DELAY_S": "0.001", "BRIDGE_TELEMETRY_ENABLED": "false",
        "BRIDGE_RESILIENCE_ENABLED": "false", "BRIDGE_DETACHED_TURNS_ENABLED": "false",
        "BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED": "1", "BRIDGE_ROUTE_CB_ENABLED": "false",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(facade, "_RUNTIME", facade._RuntimeState())  # pyright: ignore[reportPrivateUsage]
    facade._begin_retry_request(RetryBudgetConfig(), 1).release_unused()  # pyright: ignore[reportPrivateUsage]
    assert facade._RUNTIME.bucket is not None  # pyright: ignore[reportPrivateUsage]
    for _ in range(4):
        facade._RUNTIME.bucket.admit_primary()  # pyright: ignore[reportPrivateUsage]


def _upstream_ok(up: RecordingUpstream, handler: Any, _body: bytes) -> None:
    up.sse(handler, b'data: {"id":"ok","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"from-agy"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')


@contextmanager
def _gateway(
    monkeypatch: pytest.MonkeyPatch,
    on_turn: Callable[[TurnContext, StreamSink | None], TurnResult],
    *,
    single: bool = False,
) -> Iterator[tuple[int, RecordingUpstream]]:
    upstream = RecordingUpstream()
    with upstream:
        upstream.respond = lambda handler, body: _upstream_ok(upstream, handler, body)
        catalog = _catalog(upstream.base_url)
        primary = _FakeClaudeAdapter("claude-p", catalog["backends"]["claude-p"], lambda: catalog, on_turn)
        adapters: dict[str, Any] = {"claude-p": primary}
        agy: PassthroughAdapter | None = None
        if single:
            catalog["models"][MODEL_ID]["routing"]["routes"] = catalog["models"][MODEL_ID]["routing"]["routes"][:1]
            catalog["backends"].pop("agy")
            catalog["backend_order"].remove("agy")
        else:
            agy = PassthroughAdapter("agy", catalog["backends"]["agy"], lambda: catalog, server)
            adapters["agy"] = agy
        monkeypatch.setattr(server, "FLEET", catalog)
        monkeypatch.setattr(server, "BACKENDS", _Registry(adapters))
        monkeypatch.setattr(server, "AUTH_KEY", HUB_KEY)
        monkeypatch.setattr(server, "BRIDGE_KEY", HUB_KEY)
        monkeypatch.setattr(server, "TOKEN_CACHE", server.TokenCache(path=server.ROOT / ".absent-tok.env", environ={"BRIDGE_KEY": HUB_KEY}))
        monkeypatch.setattr(server, "_PENALTY_TRACKER", SimpleNamespace(get_model_status=lambda _m: {"is_penalized": False}, record_start_success=lambda _m: None, record_start_failure=lambda _m, _r: None))
        monkeypatch.setattr(server, "GUARD", SimpleNamespace(snapshot=lambda: ("safe", (), 1 << 20)))
        monkeypatch.setattr(server, "_shutting_down", False)
        monkeypatch.setattr(server, "_is_drain_enabled", lambda: False)
        monkeypatch.setattr(server, "_log", lambda _m: None)
        try:
            with RunningHTTPServer(server.Handler) as httpd:
                yield httpd.port, upstream
        finally:
            if agy is not None:
                agy.shutdown()


def _request(port: int) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    body = json.dumps({"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}], "stream": True})
    headers = {"Authorization": f"Bearer {HUB_KEY}", "Content-Type": "application/json"}
    try:
        conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
        response = conn.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read().decode()
    finally:
        conn.close()


def test_ac07_pre_byte_429_fails_over_and_trips_route_cb(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fail_primary(_ctx: TurnContext, _sink: StreamSink | None) -> TurnResult:
        calls.append("claude-p")
        raise _error(quota=True)

    with _gateway(monkeypatch, fail_primary) as (port, upstream):
        status1, _, body1 = _request(port)
        status2, _, body2 = _request(port)
    assert status1 == 200 and "from-agy" in body1
    assert status2 == 200 and "from-agy" in body2
    assert upstream.post_count == 2 and calls == ["claude-p"]


def test_ac07_single_route_returns_honest_429_and_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_transient(_ctx: TurnContext, _sink: StreamSink | None) -> TurnResult:
        raise _error(quota=False)

    with _gateway(monkeypatch, fail_transient, single=True) as (port, upstream):
        status, headers, body = _request(port)
    assert status == 429 and headers.get("retry-after") == "12"
    assert "rate_limit_transient" in body and upstream.post_count == 0

    def fail_quota(_ctx: TurnContext, _sink: StreamSink | None) -> TurnResult:
        raise _error(quota=True)

    with _gateway(monkeypatch, fail_quota, single=True) as (port, upstream):
        status_q, headers_q, body_q = _request(port)
    assert status_q == 429 and int(headers_q.get("retry-after", "0")) >= 12
    assert "quota_exhausted" in body_q and upstream.post_count == 0


def test_ac08_post_byte_is_200_without_failover_or_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_mid_stream(_ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult:
        assert sse_writer is not None and sse_writer("content", "partial-chunk") is True
        raise _error(live_sent=1)

    with _gateway(monkeypatch, fail_mid_stream) as (port, upstream):
        status, headers, body = _request(port)
    assert status == 200 and "retry-after" not in headers and upstream.post_count == 0
    assert "partial-chunk" in body and "data: [DONE]" in body


_STUB = """
import json, os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    meth, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if meth == "initialize":
        send({"id": rid, "result": {"userAgent": "fake-codex"}})
    elif meth == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "th-live"}}})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "tu-live"}}})
        send({"method": "error", "params": {"threadId": p["threadId"], "turnId": "tu-live", "willRetry": True, "error": {"message": "Too many requests", "codexErrorInfo": "rateLimitExceeded", "additionalDetails": json.dumps({"retry_after": 12})}}})
        time.sleep(30.0)
"""


def test_ac10_live_stub_runtime_fails_fast_and_kills_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", "1")
    stub_py = tmp_path / "stub_codex.py"
    pid_file = tmp_path / "stub.pid"
    stub_py.write_text(_STUB, encoding="utf-8")
    driver = CodexAppServerV2Driver()
    pool = ResidentProcessPool(StdioPoolConfig(max_slots=2, lease_wait_s=2.0, cancel_grace_s=1.0, idle_timeout_s=IDLE_TIMEOUT_S, enabled=False))
    rt = ResidentBridgeRuntime(pool, driver)
    ident = resolve_resident_identity(IdentityInputs(request={}, headers={}, extra={}, secret=_SECRET, trusted_principal_hash="own", review_profile="standard", protocol="codex-app-server-v2"))
    env = ResidentTurnEnvelope(identity=ident, backend_id="codex", model="gpt-6.1-sol", effort="low", cwd_norm=str(tmp_path), secret=_SECRET, review_profile="standard", rpc=Transcript(items=(TranscriptItem("user", "hi", "d1"),), runnable=True), full_prompt="hi")
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            _ = list(rt.execute_turn(env, ResidentTurnOptions(argv_builder=lambda: [sys.executable, "-u", str(stub_py), str(pid_file)])))
    finally:
        pool.shutdown()
    elapsed = time.monotonic() - started
    assert "[res429" in str(exc_info.value) and elapsed < STUB_SLEEP_S / 2 < IDLE_TIMEOUT_S
    resp = build_turn_error(exc_info.value)
    assert resp.status == 429 and resp.headers == {"Retry-After": "12"}
    pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_council_f003_f004_legacy_2arg_handler_and_content_length_filtered() -> None:
    from core.resident_failover import _supports_extra_headers, send_json_with_headers

    calls2: list[tuple[int, dict[str, object]]] = []
    calls3: list[tuple[int, dict[str, object], dict[str, str] | None]] = []

    class _Legacy2:
        def _send(self, code: int, payload: dict[str, object]) -> None:
            calls2.append((code, payload))

    class _Modern3:
        def _send(self, code: int, payload: dict[str, object], *, extra_headers: dict[str, str] | None = None) -> None:
            calls3.append((code, payload, extra_headers))

    send_json_with_headers(_Legacy2(), 429, {"e": 1}, {"Retry-After": "12", "Content-Length": "99"})
    send_json_with_headers(_Modern3(), 429, {"e": 1}, {"Retry-After": "12", "Content-Length": "99"})
    assert calls2 == [(429, {"e": 1})] and calls3 == [(429, {"e": 1}, {"Retry-After": "12"})]
    assert _supports_extra_headers(None) is False


_OVERLOAD_STUB = """
import json, os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    meth, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if meth == "initialize":
        send({"id": rid, "result": {"userAgent": "codex/0.173.0"}})
    elif meth == "thread/start":
        send({"id": rid, "result": {"thread": {"id": "th-ovl"}}})
    elif meth == "turn/start":
        send({"id": rid, "result": {"turn": {"id": "tu-ovl"}}})
        send({"method": "error", "params": {"threadId": p["threadId"], "turnId": "tu-ovl", "willRetry": True, "error": {"message": "Selected model is at capacity", "codexErrorInfo": "serverOverloaded", "additionalDetails": json.dumps({"retry_after": 15})}}})
        time.sleep(30.0)
"""


def test_ac11_live_stub_overload_fails_fast_503_and_kills_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_OVERLOAD_FAST_FAIL_ENABLED", "1")
    stub_py = tmp_path / "stub_codex_overload.py"
    pid_file = tmp_path / "stub_overload.pid"
    _ = stub_py.write_text(_OVERLOAD_STUB, encoding="utf-8")
    driver = CodexAppServerV2Driver()
    pool = ResidentProcessPool(StdioPoolConfig(max_slots=2, lease_wait_s=2.0, cancel_grace_s=1.0, idle_timeout_s=IDLE_TIMEOUT_S, enabled=False))
    rt = ResidentBridgeRuntime(pool, driver)
    ident = resolve_resident_identity(IdentityInputs(request={}, headers={}, extra={}, secret=_SECRET, trusted_principal_hash="own", review_profile="standard", protocol="codex-app-server-v2"))
    env = ResidentTurnEnvelope(identity=ident, backend_id="codex", model="gpt-6.1-sol", effort="low", cwd_norm=str(tmp_path), secret=_SECRET, review_profile="standard", rpc=Transcript(items=(TranscriptItem("user", "hi", "d1"),), runnable=True), full_prompt="hi")
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError) as exc_info:
            _ = list(rt.execute_turn(env, ResidentTurnOptions(argv_builder=lambda: [sys.executable, "-u", str(stub_py), str(pid_file)])))
    finally:
        pool.shutdown()
    elapsed = time.monotonic() - started
    assert "[reshttp status=503 retry_after=15]" in str(exc_info.value) and elapsed < STUB_SLEEP_S / 2
    resp = build_turn_error(exc_info.value)
    assert (resp.status, resp.error_type, resp.code) == (503, "service_unavailable", "server_overloaded")
    assert resp.headers == {"Retry-After": "15"}
    pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
