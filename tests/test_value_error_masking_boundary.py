"""Сокетные интеграционные и негативные тесты границы ошибок ValueError (W5)."""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import re
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sq_test_support import SqPaths, sq_isolation as sq_isolation

from adapters.passthrough_adapter import PassthroughAdapter
from core import passthrough_facade, sq_composition
from core.http_error_boundary import handle_post_exception
from core.model_penalty import ModelPenaltyTracker
from core.route_cb import RouteCB
from core.routing_contract import routes_catalog_hash
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.stdio_resident.sse_error_bridge import DEFAULT_LOG_MAX_CHARS

MODEL = "ve-boundary-model"
BACKENDS = ("ve-a", "ve-b")
Script = Callable[[Any], None]


def _ok(sink: Any) -> None:
    body = json.dumps(
        {"choices": [{"index": 0, "message": {"content": "ok"}, "finish_reason": "stop"}]}
    ).encode()
    sink.start(200, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    sink.write(body)


def _sse_then_raise(message: str) -> Script:
    def run(sink: Any) -> None:
        sink.start(200, [("Content-Type", "text/event-stream")])
        chunk = {"choices": [{"index": 0, "delta": {"content": "part"}, "finish_reason": None}]}
        sink.write(f"data: {json.dumps(chunk)}\n\n".encode())
        raise ValueError(message)

    return run


def _raise_script(exc: Exception) -> Script:
    def run(_sink: Any) -> None:
        raise exc

    return run


class _Upstream(PassthroughAdapter):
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

    @property
    def status_lines(self) -> int:
        return self.raw.count(b"HTTP/1.1 ")


@dataclass
class Gateway:
    server: Any
    upstreams: dict[str, _Upstream]
    model: dict[str, Any]
    logs: list[str] = field(default_factory=list)

    def post(self, **extra: object) -> Wire:
        payload = json.dumps(
            {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], **extra}
        ).encode()
        close = "" if extra.get("stream") else "Connection: close\r\n"
        head = (
            "POST /v1/chat/completions HTTP/1.1\r\nHost: ve\r\n"
            "Content-Type: application/json\r\nX-Request-Id: req_ve_boundary_01\r\n"
            f"Content-Length: {len(payload)}\r\n{close}\r\n"
        ).encode()
        (accepted, client), received = socket.socketpair(), bytearray()
        with client:
            client.settimeout(5.0)
            self.server.process_request(accepted, ("127.0.0.1", 0))
            client.sendall(head + payload)
            with contextlib.suppress(TimeoutError, ConnectionResetError):
                while chunk := client.recv(65536):
                    received += chunk
        return Wire(bytes(received))


def _configure_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    model: dict[str, Any],
    upstreams: dict[str, _Upstream],
    logs: list[str],
) -> Any:
    host: Any = importlib.import_module("server")
    fleet = {**host.FLEET, "models": {**host.FLEET["models"], MODEL: model}}
    for name, value in (
        ("FLEET", fleet),
        ("BACKENDS", _Registry(upstreams)),
        ("_log", logs.append),
        ("_auth_ok", lambda _handler: True),
        ("_PENALTY_TRACKER", ModelPenaltyTracker(tmp_path / "penalties.json")),
        ("_QUOTA_CB_CACHE", host.QuotaCircuitBreakerCache(tmp_path / "hub-quota.json")),
        ("_MODEL_NOTES_FILTER", host.ModelNotesFilter(tmp_path / "notes.md")),
    ):
        monkeypatch.setattr(host, name, value)
    return host


@pytest.fixture
def gateway(
    sq_isolation: SqPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Gateway]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BRIDGE_TRANSPORT_ROUTING_ENABLED", "1")
    routes = [{"route_id": name, "backend": name, "weight": 1, "priority": 0} for name in BACKENDS]
    model: dict[str, Any] = {
        "id": MODEL, "name": MODEL, "backend": BACKENDS[0], "context_window": 100000,
        "max_tokens": 1000, "input": ["text"], "efforts": ["high"], "default_effort": "high",
        "routing": {"enabled": True, "routes": routes, "catalog_hash": routes_catalog_hash(routes)},
    }
    upstreams = {
        name: _Upstream(name, lambda: {"models": {MODEL: model}, "order": [MODEL]})
        for name in BACKENDS
    }
    logs: list[str] = []
    host = _configure_host(monkeypatch, tmp_path, model, upstreams, logs)
    monkeypatch.setattr(passthrough_facade, "_RUNTIME", passthrough_facade._RuntimeState())  # pyright: ignore[reportPrivateUsage]
    runtime = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0.0),
        tmp_path / "sq-mirror.json",
        tmp_path / "sq-checkpoint.json",
    )
    monkeypatch.setattr(sq_composition, "_runtime", runtime)
    policy = {"failure_threshold": 1, "file_lock_timeout_s": 0.05, "file_lock_poll_s": 0.01}
    sq_isolation.dynamic_config.write_text(
        json.dumps({"BRIDGE_SLIDING_QUARANTINE_ENABLED": True, "sliding_quarantine": policy}),
        encoding="utf-8",
    )
    srv = host.Server(("127.0.0.1", 0), host.Handler, bind_and_activate=False)
    try:
        yield Gateway(srv, upstreams, model, logs)
    finally:
        srv.server_close()


def _error_logs(logs: list[str]) -> list[str]:
    return [line for line in logs if "http_post_internal_value_error" in line]


def test_socket_client_transport_seed_still_400(gateway: Gateway) -> None:
    wire = gateway.post(transport_seed=12345)
    assert (wire.status, wire.status_lines) == (400, 1), wire.raw
    assert b"invalid transport controls" in wire.raw
    assert _error_logs(gateway.logs) == []


def test_socket_sq_checkpoint_capacity_is_503_and_skips_route_cb(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("BRIDGE_ROUTE_CB_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_ROUTE_CB_FAILURE_THRESHOLD", "1")
    penalized: list[object] = []
    orig = RouteCB.record_failure

    def spy(breaker: RouteCB, key: Any, *args: Any, **kwargs: Any) -> str:
        penalized.append(key)
        return orig(breaker, key, *args, **kwargs)

    monkeypatch.setattr(RouteCB, "record_failure", spy)
    for upstream in gateway.upstreams.values():
        upstream.script = _raise_script(ValueError("SQ checkpoint pending capacity exceeded"))
    with caplog.at_level(logging.WARNING):
        wire = gateway.post()
    assert (wire.status, wire.status_lines) == (503, 1), wire.raw
    assert b"sq_storage_unavailable" in wire.raw
    assert b"Retry-After: 5" in wire.raw
    assert penalized == []
    assert "checkpoint_capacity_exceeded" in caplog.text


def test_socket_internal_value_error_is_500_without_leaking_text(gateway: Gateway) -> None:
    for upstream in gateway.upstreams.values():
        upstream.script = _raise_script(ValueError("attempt_phase_transition_invalid"))
    wire = gateway.post()
    assert (wire.status, wire.status_lines) == (500, 1), wire.raw
    assert b"internal server error" in wire.raw
    assert all(
        bad not in wire.raw
        for bad in (b"invalid transport controls", b"attempt_phase_transition_invalid")
    )
    lines = _error_logs(gateway.logs)
    expected = ("req_id=", f"model={MODEL}", "exc_type=ValueError", "location=test_value_error_masking_boundary.py:")
    assert len(lines) == 1 and all(part in lines[0] for part in expected)


def _assert_secret_absent(raw: bytes, line: str, caplog_text: str, forbidden: tuple[str, ...]) -> None:
    match = re.search(r"msg=(.*)$", line)
    assert match is not None and len(match.group(1)) <= DEFAULT_LOG_MAX_CHARS
    assert all(
        token.encode() not in raw and token not in line and token not in caplog_text
        for token in forbidden
    )


@pytest.mark.parametrize(
    ("message", "forbidden"),
    [
        (
            "bad key Bearer sk-secret123456789012345678901234 "
            "api_key=sk-ant-abc123456789012345678901234 " + "z" * 400,
            ("sk-secret", "sk-ant-"),
        ),
        (
            "word " * 30 + "Bearer sk-edge123456789012345678901234",
            ("sk-edge",),
        ),
    ],
)
def test_socket_secret_in_value_error_redacted_before_truncation(
    gateway: Gateway,
    caplog: pytest.LogCaptureFixture,
    message: str,
    forbidden: tuple[str, ...],
) -> None:
    for upstream in gateway.upstreams.values():
        upstream.script = _raise_script(ValueError(message))
    with caplog.at_level(logging.ERROR):
        wire = gateway.post()
    assert (wire.status, wire.status_lines) == (500, 1), wire.raw
    assert b"internal server error" in wire.raw
    lines = _error_logs(gateway.logs)
    assert len(lines) == 1
    _assert_secret_absent(wire.raw, lines[0], caplog.text, forbidden)


def test_socket_internal_value_error_after_sse_headers_no_second_status(gateway: Gateway) -> None:
    for upstream in gateway.upstreams.values():
        upstream.script = _sse_then_raise("boom after sse start")
    wire = gateway.post(stream=True)
    assert (wire.status, wire.status_lines) == (200, 1), wire.raw
    assert b"invalid transport controls" not in wire.raw
    assert b"internal server error" not in wire.raw
    assert len(_error_logs(gateway.logs)) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_socket_host_log_oserror_keeps_http_contract(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    raised: list[bool] = []

    def _broken_log(line: str) -> None:
        if "http_post_internal_value_error" in line:
            raised.append(True)
            raise OSError("log disk full")

    monkeypatch.setattr(importlib.import_module("server"), "_log", _broken_log)
    script = _sse_then_raise("boom after sse") if stream else _raise_script(ValueError("orig_boom"))
    for upstream in gateway.upstreams.values():
        upstream.script = script
    wire = gateway.post(stream=stream)
    assert raised == [True]
    assert (wire.status, wire.status_lines) == ((200, 1) if stream else (500, 1)), wire.raw
    assert all(bad not in wire.raw for bad in (b"orig_boom", b"log disk full"))
    if not stream:
        assert b"internal server error" in wire.raw


def test_non_value_error_not_swallowed() -> None:
    with pytest.raises(RuntimeError, match="unexpected_boom"):
        handle_post_exception(object(), object(), RuntimeError("unexpected_boom"))
