"""Контрактные проверки маршрутизации и изоляции коротких проб бэкендов."""

from __future__ import annotations

import http.client
import re
import socket
import threading
from collections.abc import Callable
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from core import sq_probe_senders
from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget, ProbeUnavailable
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_probe_gigachat import GigaChatProbeAdapter
from core.sq_probe_http import PassthroughProbeAdapter, build_probe_session_id
from core.sq_probe_senders import _gopro_chat_headers, _ProbeSession
from core.sq_probe_stdio import StdioProbeAdapter, build_stdio_probe_request
from core.sq_types import Outcome, PairKey

KINDS = ("passthrough", "gigachat_gopro_openai", "stdio_resident")

class ProbeRecorder:
    """Заменяет транспорт и записывает параметры единственной попытки."""

    def __init__(self, reply: int | Exception = 200) -> None:
        """Сохраняет ответ либо исключение без обращения к реальному бэкенду."""
        self.reply = reply
        self.calls: list[tuple[ProbeTarget, dict[str, object], float]] = []

    def run(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, str]:
        """Записывает вызов и возвращает настроенный код либо ошибку."""
        self.calls.append((target, payload, timeout_s))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply, "private backend output"

    def send(
        self, target: ProbeTarget, payload: dict[str, object], timeout_s: float
    ) -> tuple[int, dict[str, str], str]:
        """Адаптирует записывающий исполнитель к HTTP-контракту."""
        code, output = self.run(target, payload, timeout_s)
        return code, {}, output

def make_target(kind: str, enabled: bool = True, deadline_s: float = 5.0) -> ProbeTarget:
    """Создаёт цель с отдельными идентификаторами модели и маршрута."""
    return ProbeTarget(
        pair=PairKey("probe-model", "probe-route"),
        backend_kind=kind,
        enabled=enabled,
        epoch=7,
        deadline_s=deadline_s,
    )

def make_adapter(kind: str, recorder: ProbeRecorder) -> ProbeBackendAdapter:
    """Подключает записывающий транспорт к адаптеру нужного вида."""
    if kind == "passthrough":
        return PassthroughProbeAdapter(recorder.send)
    if kind == "gigachat_gopro_openai":
        return GigaChatProbeAdapter(recorder.send)
    return StdioProbeAdapter(recorder.run)

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (200, Outcome.SUCCESS),
        (429, Outcome.FAIL_429),
        (503, Outcome.FAIL_503),
        (TimeoutError("private timeout"), Outcome.FAIL_TIMEOUT),
        (PermissionError("private permission"), Outcome.FAIL_TRANSPORT),
        (OSError("private transport"), Outcome.FAIL_TRANSPORT),
        (1, Outcome.FAIL_TRANSPORT),
    ],
)
def test_dispatch_outcomes(kind: str, reply: int | Exception, expected: Outcome) -> None:
    """Проверяет исход, эпоху и отсутствие повторов для всех трёх транспортов."""
    target = make_target(kind)
    recorder = ProbeRecorder(reply)
    dispatcher = ProbeDispatcher()
    dispatcher.register(kind, make_adapter(kind, recorder))
    result = dispatcher.dispatch(target, 42.0)
    assert result.outcome == expected
    assert (result.pair, result.epoch, result.at_s) == (target.pair, 7, 42.0)
    assert len(recorder.calls) == 1
    assert result.status_code == (reply if isinstance(reply, int) else None)
    assert "private" not in result.detail

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("deadline_s", [0.25, 5.0])
def test_dispatch_minimal_requests(kind: str, deadline_s: float) -> None:
    """Проверяет параметры пробы и передачу короткого таймаута исполнителю."""
    target = make_target(kind, deadline_s=deadline_s)
    recorder = ProbeRecorder()
    dispatcher = ProbeDispatcher()
    dispatcher.register(kind, make_adapter(kind, recorder))
    assert dispatcher.dispatch(target, 1.0).outcome == Outcome.SUCCESS
    assert len(recorder.calls) == 1
    received, payload, timeout_s = recorder.calls[0]
    assert received is target
    assert timeout_s == deadline_s <= 5.0
    if kind == "stdio_resident":
        assert_stdio_options(payload, deadline_s)
    else:
        assert payload["max_tokens"] == 1
        assert "tools" not in payload
        assert payload["model"] == target.pair.model_id
        if kind == "gigachat_gopro_openai":
            assert payload["reasoning_effort"] == "off"
        else:
            assert set(payload) == {"model", "max_tokens", "messages", "stream"}
            assert "session_affinity" not in payload

def assert_probe_key(value: object) -> None:
    """Проверяет префикс служебной сессии и случайный двенадцатизначный суффикс."""
    assert isinstance(value, str)
    assert re.fullmatch(r"sq-probe-[0-9a-f]{12}", value)

def assert_stdio_options(payload: dict[str, object], deadline_s: float) -> None:
    """Проверяет изоляцию stdio и явное отключение инструментов и рассуждений."""
    assert payload["prompt"] == "Reply OK"
    assert payload["effort"] == ""
    assert payload["emulate_tools"] is False
    assert payload["tools"] is None
    assert payload["ephemeral"] is True
    assert payload["trusted_owner_hash"] == "internal-quarantine-probe"
    assert payload["timeout_s"] == deadline_s
    assert_probe_key(payload["chat_key"])

@pytest.mark.parametrize("kind", ["passthrough", "stdio_resident"])
def test_dispatch_fresh_sessions(kind: str) -> None:
    """Повторные пробы одного маршрута используют разные временные сессии."""
    target, recorder, dispatcher = make_target(kind), ProbeRecorder(), ProbeDispatcher()
    dispatcher.register(kind, make_adapter(kind, recorder))
    assert all(dispatcher.dispatch(target, at).outcome is Outcome.SUCCESS for at in (1.0, 2.0))
    if kind == "stdio_resident":
        assert recorder.calls[0][1]["chat_key"] != recorder.calls[1][1]["chat_key"]
    else:
        assert "session_affinity" not in recorder.calls[0][1]
        s1, s2 = build_probe_session_id(), build_probe_session_id()
        assert (assert_probe_key(s1), assert_probe_key(s2), s1 != s2)[-1]

def test_stdio_zero_exit_success() -> None:
    """Нулевой код выхода stdio считается успехом через диспетчер."""
    recorder = ProbeRecorder(0)
    dispatcher = ProbeDispatcher()
    dispatcher.register("stdio_resident", StdioProbeAdapter(recorder.run))
    result = dispatcher.dispatch(make_target("stdio_resident"), 1.0)
    assert result.outcome == Outcome.SUCCESS
    assert result.status_code == 0
    assert len(recorder.calls) == 1

@pytest.mark.parametrize("reply", [-1, 201, 500])
def test_stdio_other_codes_fail_transport(reply: int) -> None:
    """Непредусмотренные коды stdio не принимаются за успешный выход."""
    dispatcher = ProbeDispatcher()
    recorder = ProbeRecorder(reply)
    dispatcher.register("stdio_resident", StdioProbeAdapter(recorder.run))
    result = dispatcher.dispatch(make_target("stdio_resident"), 1.0)
    assert result.outcome == Outcome.FAIL_TRANSPORT
    assert len(recorder.calls) == 1

def test_stdio_unconfigured_fails_closed() -> None:
    """Без исполнителя stdio безопасно отказывает даже при прямом вызове."""
    target = make_target("stdio_resident")
    adapter = StdioProbeAdapter()
    assert not adapter.ready(target)
    with pytest.raises(ProbeUnavailable, match="probe_runner_not_configured"):
        adapter.probe(target, 1.0)
    dispatcher = ProbeDispatcher()
    dispatcher.register("stdio_resident", adapter)
    with pytest.raises(ProbeUnavailable, match="probe_unavailable"):
        dispatcher.dispatch(target, 1.0)

@pytest.mark.parametrize(
    ("kind", "enabled"),
    [(kind, False) for kind in KINDS] + [("droid", False), ("droid", True)],
)
def test_dispatch_disabled_skips_adapters(kind: str, enabled: bool) -> None:
    """Droid и выключенные цели пропускаются до вызова любого адаптера."""
    recorder = ProbeRecorder()
    dispatcher = ProbeDispatcher()
    for registered in (*KINDS, "droid"):
        dispatcher.register(registered, make_adapter(registered, recorder))
    result = dispatcher.dispatch(make_target(kind, enabled), 42.0)
    assert result.outcome == Outcome.FAIL_OTHER
    assert result.detail == "probe_skipped_disabled"
    assert result.at_s == 42.0
    assert recorder.calls == []

@pytest.mark.parametrize(
    ("deadline_s", "cleanup_s", "retries", "field"),
    [
        (0.0, 1.0, 0, "deadline_s"),
        (float("nan"), 1.0, 0, "deadline_s"),
        (5.0, -1.0, 0, "cleanup_s"),
        (5.0, float("inf"), 0, "cleanup_s"),
        (5.0, 1.0, 1, "retries"),
        (5.0, 1.0, -1, "retries"),
    ],
)
def test_target_rejects_invalid_limits(
    deadline_s: float, cleanup_s: float, retries: int, field: str
) -> None:
    """VER-006: неконечные и неположительные лимиты и повторы запрещены."""
    with pytest.raises(ValueError, match=field):
        ProbeTarget(
            pair=PairKey("probe-model", "probe-route"),
            backend_kind="stdio_resident",
            enabled=True,
            epoch=7,
            deadline_s=deadline_s,
            cleanup_s=cleanup_s,
            retries=retries,
        )

def test_stdio_builder_does_not_reuse_options() -> None:
    """Каждый вызов строителя возвращает собственные параметры и ключ сессии."""
    target = make_target("stdio_resident", deadline_s=0.25)
    first = build_stdio_probe_request(target)
    second = build_stdio_probe_request(target)
    assert first is not second
    assert first["chat_key"] != second["chat_key"]
    assert_stdio_options(first, 0.25)
    assert_stdio_options(second, 0.25)

@pytest.mark.parametrize("kind", KINDS)
def test_configurable_probe_limits(kind: str) -> None:
    """VER-006: limits above former constants reach the configured executor."""
    target = replace(make_target(kind), deadline_s=7.0, cleanup_s=2.0,
                     max_tokens=3, response_max_bytes=2048)
    recorder = ProbeRecorder()
    result = make_adapter(kind, recorder).probe(target, 1.0)
    assert result.outcome is Outcome.SUCCESS
    received, payload, timeout = recorder.calls[0]
    assert received is target and timeout == 7.0
    assert payload["max_tokens"] == 3
    if kind == "stdio_resident":
        assert payload["max_output_bytes"] == 2048
        assert payload["cancel_event"] is target.cancel_event
        assert payload["suppress_builtin_tools"] is True
        assert payload["idle_timeout_s"] == payload["safety_cap_s"] == 7.0

@pytest.mark.parametrize("field,value", [("max_tokens", 0), ("max_tokens", 1.5),
    ("response_max_bytes", -1), ("response_max_bytes", True)])
def test_target_rejects_invalid_buffer_limits(field: str, value: object) -> None:
    """VER-006: buffer limits are strictly positive integers."""
    with pytest.raises(ValueError, match=field):
        replace(make_target("stdio_resident"), **{field: value})

def _serve_truncated(
    srv: socket.socket, raw: bytes, on_third: Callable[[], None] | None
) -> None:
    with srv:
        for idx in range(3):
            with srv.accept()[0] as c, c.makefile("rb") as f:
                any(ln == b"\r\n" for ln in iter(f.readline, b""))
                if idx == 2 and on_third is not None:
                    on_third()
                c.sendall(raw)

def _truncated_chunked_port(status: int, on_third: Callable[[], None] | None = None) -> int:
    srv = socket.create_server(("127.0.0.1", 0))
    raw = (f"HTTP/1.1 {status} Auth\r\nTransfer-Encoding: chunked\r\n"
           "X-Auth-Reason: revoked\r\n\r\n5\r\nabc").encode()
    threading.Thread(target=_serve_truncated, args=(srv, raw, on_third), daemon=True).start()
    return int(srv.getsockname()[1])

def _probe_session(port: int, target: ProbeTarget, cancel: Event | None = None) -> _ProbeSession:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    return _ProbeSession(conn, target, Event() if cancel is None else cancel, 2.0)

@pytest.mark.parametrize("status", (401, 403))
def test_truncated_chunked_auth_error_preserves_terminal_status(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = make_target("passthrough")
    port = _truncated_chunked_port(status, on_third=target.cancel_event.set)
    reply = _probe_session(port, target).exchange("/v1", b"{}", {})
    disp = ProbeDispatcher()
    disp.register("passthrough", PassthroughProbeAdapter(lambda *_a: reply))
    monkeypatch.setattr(sq_probe_senders, "build_outbound_headers", lambda *_a, **_k: {})
    creds = (SimpleNamespace(basic_authorization=lambda: "Basic tok"),
             SimpleNamespace(token_path="/oauth"), None)
    gopro = _gopro_chat_headers(_probe_session(port, target), creds)
    assert isinstance(gopro, tuple)
    assert (reply[0], reply[2], "X-Auth-Reason" in reply[1], gopro[0], gopro[2],
            "X-Auth-Reason" in gopro[1], disp.dispatch(target, 42.0).outcome) == (
        status, "", True, status, "", True, Outcome.FAIL_TERMINAL)
    with pytest.raises(ProbeUnavailable, match="probe_cancelled"):
        _probe_session(port, target, target.cancel_event).exchange("/v1", b"{}", {})
