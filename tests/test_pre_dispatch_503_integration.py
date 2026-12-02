"""Интеграционные тесты журнала pre-dispatch 503 на реальном server.Handler._send."""

from __future__ import annotations

import io
import re
import socket
from typing import Any

import pytest

import server
from core.http_accept import AdmissionBudget, BridgeIOConfig, ConnectionTracker, send_overloaded_503
from core.resilience import ResilienceError
from test_bridge_strict import REJECT_STRICT

_AUDIT_RE = r"pre_dispatch_503 status=503 request_id=\S+ model=\S+ reason={short} source=http"


class _FakeHandler(server.Handler):
    """Фейковый Handler: реальные _send/do_POST/_serve_resilient, транспорт без сокета."""

    def __init__(self, path: str = "/v1/messages") -> None:
        # Без super().__init__: сетевой сокет не нужен, поля заполняются вручную.
        self.path = path
        self.headers = {"X-Request-Id": "req_it_503"}
        self.client_address = ("127.0.0.1", 54321)
        self.wfile = io.BytesIO()
        self.statuses: list[int] = []
        self._pre_dispatch_503_scope = True
        self._req_meta = {"model": "claude-sonnet-5-5"}

    def send_response(self, code: int, message: str | None = None) -> None:
        """Фиксировать статус вместо записи в сокет."""
        self.statuses.append(int(code))

    def send_header(self, keyword: str, value: str) -> None:
        """Заголовки не пишутся на wire."""

    def end_headers(self) -> None:
        """Завершение заголовков — no-op."""


class _NoReadSocket(socket.socket):
    """Сокет-заглушка: копит отправленное и считает вызовы recv."""

    def __new__(cls) -> _NoReadSocket:
        obj = socket.socket.__new__(cls)
        obj.sent = []
        obj.recv_calls = 0
        return obj

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, size: int, flags: int = 0) -> bytes:
        self.recv_calls += 1
        raise AssertionError("pre-dispatch 503 не должен читать сокет")


@pytest.fixture(autouse=True)
def lines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Перехват server._log и детерминированный флаг журнала."""
    captured: list[str] = []
    monkeypatch.delenv("PRE_DISPATCH_503_LOG_ENABLED", raising=False)
    monkeypatch.setattr(server, "_log", captured.append)
    return captured


def _audits(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("pre_dispatch_503 ")]


@pytest.mark.parametrize("reason", ["model_limit_blocked", "model_penalized", "muse_usage_exhausted", "overloaded", "resilience"])
def test_send_503_pre_dispatch_writes_audit(lines: list[str], reason: str) -> None:
    handler = _FakeHandler()
    handler._send(503, {"error": {"message": "busy", "type": reason}})
    audits = _audits(lines)
    assert len(audits) == 1
    assert re.fullmatch(_AUDIT_RE.format(short=reason), audits[0]), audits[0]
    assert "request_id=req_it_503" in audits[0]
    assert handler.statuses == [503]
    assert b'"type"' in handler.wfile.getvalue()  # тело ответа ушло клиенту


def test_zero_canon_reason_is_short_not_masked(lines: list[str]) -> None:
    handler = _FakeHandler()
    handler._send(503, {"error": {"type": "zero_canon_unsupported_by_driver"}})
    audit = _audits(lines)[0]
    assert "reason=zc_driver_unsup" in audit
    assert "reason=***" not in audit


@pytest.mark.parametrize(("code", "scope"), [(200, True), (429, True), (503, False)])
def test_no_audit_outside_503_or_scope(lines: list[str], code: int, scope: bool) -> None:
    handler = _FakeHandler()
    handler._pre_dispatch_503_scope = scope
    handler._send(code, {"error": {"type": "overloaded"}})
    assert _audits(lines) == []
    assert handler.statuses == [code]


def test_unset_pre_dispatch_scope_defaults_to_false(lines: list[str]) -> None:
    handler = _FakeHandler()
    del handler._pre_dispatch_503_scope
    assert not hasattr(handler, "_pre_dispatch_503_scope")
    handler._send(503, {"error": {"type": "overloaded"}})
    assert _audits(lines) == []  # getattr-дефолт False: без атрибута аудит не пишется
    assert handler.statuses == [503]


def test_reject_strict_line_unchanged(lines: list[str]) -> None:
    handler = _FakeHandler()
    handler._reject(503, "overloaded", "busy")
    rejects = [line for line in lines if line.startswith("reject ")]
    assert len(rejects) == 1
    assert REJECT_STRICT.match(rejects[0]), rejects[0]
    assert len(_audits(lines)) == 1  # аудит — отдельная строка, reject не тронут


@pytest.mark.parametrize(("path", "expected"), [("/v1/messages", 1), ("/v1/quarantine/items", 0)])
def test_do_post_scope(lines: list[str], monkeypatch: pytest.MonkeyPatch, path: str, expected: int) -> None:
    handler = _FakeHandler(path)
    seen: list[bool] = []

    def fake_post(target: Any, mod: Any) -> None:
        seen.append(target._pre_dispatch_503_scope)
        target._send(503, {"error": {"type": "overloaded"}})

    monkeypatch.setattr(server._transport_facade, "handle_post", fake_post)
    handler.do_POST()
    assert seen == [bool(expected)]
    assert len(_audits(lines)) == expected


def test_serve_resilient_resets_scope_before_serve(lines: list[str]) -> None:
    handler = _FakeHandler()
    seen: list[bool] = []

    def serve() -> None:
        seen.append(handler._pre_dispatch_503_scope)
        handler._send(503, {"error": {"type": "resilience"}})  # post-dispatch 503

    handler._serve_resilient("it-503-reset", serve)
    assert seen == [False]
    assert _audits(lines) == []  # после старта serve() аудит не пишется
    assert handler.statuses == [503]


def test_qos_overloaded_503_audited(lines: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    class _BusyQoS:
        def acquire_slot(self, **_: Any) -> tuple[bool, str]:
            return False, "queue_full"

        def release_slot(self, **_: Any) -> None:
            pass

    monkeypatch.setattr(server, "get_qos_manager", lambda **_: _BusyQoS())
    handler = _FakeHandler()
    handler._serve_resilient("claude", lambda: pytest.fail("serve не должен вызываться"))
    assert handler.statuses == [503]
    assert re.fullmatch(_AUDIT_RE.format(short="overloaded"), _audits(lines)[0])


def test_resilience_reject_keeps_log_and_audits(lines: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(backend_id: str) -> Any:
        raise ResilienceError(backend_id, 1, "breaker open")

    monkeypatch.setattr(server.RESILIENCE, "acquire", deny)
    handler = _FakeHandler()
    handler._serve_resilient("claude", lambda: pytest.fail("serve не должен вызываться"))
    assert handler.statuses == [503]
    rejects = [line for line in lines if line.startswith("reject reason=resilience ")]
    assert len(rejects) == 1
    assert "reason=resilience_error" in _audits(lines)[0]


def test_http_accept_overload_logs_reject_and_audit() -> None:
    sock = _NoReadSocket()
    captured: list[str] = []
    tracker = ConnectionTracker()
    budget = AdmissionBudget(BridgeIOConfig(admission_limit=4))
    send_overloaded_503(sock, ("127.0.0.1", 12345), captured.append, tracker, budget)
    assert sock.recv_calls == 0
    assert len(sock.sent) == 1
    assert sock.sent[0].startswith(b"HTTP/1.1 503 Service Unavailable\r\n")
    assert captured[0].startswith("reject reason=overloaded model=unknown model_len=0 client=127.0.0.1:12345")
    assert captured[1] == (
        "pre_dispatch_503 status=503 request_id=- model=unknown reason=server_overloaded source=http_accept"
    )


def test_fail_open_formatter_exception(lines: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("форматтер сломан")

    monkeypatch.setattr(server, "build_pre_dispatch_503_line", boom)
    handler = _FakeHandler()
    handler._send(503, {"error": {"type": "overloaded"}})
    assert handler.statuses == [503]  # HTTP 503 всё равно отправлен клиенту
    assert handler.wfile.getvalue()
    assert _audits(lines) == []

    import core.pre_dispatch_503_log as audit_mod

    monkeypatch.setattr(audit_mod, "build_pre_dispatch_503_line", boom)
    sock = _NoReadSocket()
    captured: list[str] = []
    send_overloaded_503(sock, ("127.0.0.1", 1), captured.append, ConnectionTracker(), AdmissionBudget(BridgeIOConfig(admission_limit=4)))
    assert sock.recv_calls == 0 and len(sock.sent) == 1
    assert len(captured) == 1 and captured[0].startswith("reject reason=overloaded ")
