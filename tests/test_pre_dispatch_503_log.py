"""Контрактные L1-тесты безопасного журнала pre-dispatch 503."""

from __future__ import annotations

import ast
import socket
import time
from pathlib import Path
from typing import override
from typing import Any

import pytest

from core.http_accept import AdmissionBudget, BridgeIOConfig, ConnectionTracker, send_overloaded_503
from core.log_redaction import redact_log_text
from core.pre_dispatch_503_log import (
    REASON_SHORT_MAP,
    build_pre_dispatch_503_line,
    extract_503_reason,
    format_pre_dispatch_503,
    is_pre_dispatch_503_log_enabled,
    short_reason_code,
)

_SECRET = "Bearer sk-secret-1234567890abcdef"
_INJECTION = "\nexec model=evil"
_ALL_REASONS = (*REASON_SHORT_MAP, "x" * 40)
_MODULE = Path(__file__).resolve().parents[1] / "core" / "pre_dispatch_503_log.py"


@pytest.mark.parametrize("reason", _ALL_REASONS)
def test_all_reason_codes_survive_real_redaction(reason: str) -> None:
    line = format_pre_dispatch_503("req_12345678", "model", reason, "unit")
    assert f"reason={short_reason_code(reason)}" in line
    assert "reason=***" not in line
    assert len(short_reason_code(reason)) <= 23
    assert redact_log_text(line) == line


def test_long_reason_is_stable_and_collision_resistant() -> None:
    first = "long_reason_" + "a" * 40
    second = "long_reason_" + "b" * 40
    assert short_reason_code(first) == short_reason_code(first)
    assert short_reason_code(first) != short_reason_code(second)
    assert short_reason_code(" Zero Canon Unsupported By Driver ") == "zc_driver_unsup"


def test_extract_reason_type_then_code_then_default() -> None:
    assert extract_503_reason({"error": {"type": "route_unavailable", "code": "x"}}) == "route_unavailable"
    assert extract_503_reason({"error": {"code": "model_penalized"}}) == "model_penalized"
    assert extract_503_reason({"error": {"type": "", "code": ""}}) == "overloaded"
    assert extract_503_reason(None) == "overloaded"
    assert extract_503_reason({"error": "bad"}) == "overloaded"


def test_hundred_requests_have_no_leaks_or_log_injection() -> None:
    for index in range(100):
        line = format_pre_dispatch_503(
            f"req_{index}{_SECRET}{_INJECTION}",
            f"model-{index} {_SECRET}{_INJECTION}",
            "model_limit_blocked",
            "unit",
        )
        assert "sk-secret-1234567890abcdef" not in line
        assert "exec model=evil" not in line
        assert "\n" not in line and "\r" not in line
        assert line.startswith("pre_dispatch_503 status=503 request_id=- model=")


def test_request_id_and_model_fallbacks_and_whitespace_removal() -> None:
    line = format_pre_dispatch_503(None, " a b\r\nc ", None, " test source ")
    assert line == (
        "pre_dispatch_503 status=503 request_id=- model=abc "
        "reason=overloaded source=testsource"
    )
    assert format_pre_dispatch_503("", "", "", "") == (
        "pre_dispatch_503 status=503 request_id=- model=unknown "
        "reason=overloaded source=unknown"
    )


def test_custom_redactor_is_applied() -> None:
    line = format_pre_dispatch_503("req_12345678", "model", "overloaded", "unit", redact_fn=str.upper)
    assert line.startswith("PRE_DISPATCH_503 STATUS=503")


def test_flag_can_disable_log_and_builder_returns_none() -> None:
    assert is_pre_dispatch_503_log_enabled(None) is True
    assert is_pre_dispatch_503_log_enabled({}) is True
    for value in ("0", "false", "OFF", " no "):
        env = {"PRE_DISPATCH_503_LOG_ENABLED": value}
        assert is_pre_dispatch_503_log_enabled(env) is False
        assert build_pre_dispatch_503_line({}, {}, env=env) is None


def test_builder_resolves_model_and_extracts_reason() -> None:
    calls: list[dict[str, Any]] = []

    def resolve(ctx: dict[str, Any]) -> str:
        calls.append(ctx)
        return "resolved-model"

    ctx: dict[str, Any] = {"request_id": "req_12345678", "source": "gate"}
    line = build_pre_dispatch_503_line(
        ctx,
        {"error": {"type": "zero_canon_unsupported_by_driver"}},
        env={},
        resolve_model=resolve,
    )
    assert calls == [ctx]
    assert line is not None
    assert "model=resolved-model reason=zc_driver_unsup source=gate" in line


def test_builder_without_resolver_uses_context_and_defaults() -> None:
    line = build_pre_dispatch_503_line({"model": "ctx-model"}, None, env={})
    assert line == (
        "pre_dispatch_503 status=503 request_id=- model=ctx-model "
        "reason=overloaded source=pre_dispatch"
    )


class _MockSocket(socket.socket):
    """Транспортная заглушка: реальный тип сокета, но без сетевых вызовов."""

    def __new__(cls) -> _MockSocket:
        instance = socket.socket.__new__(cls)
        instance.sent = []
        instance.recv_calls = 0
        return instance

    @override
    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    @override
    def recv(self, size: int, flags: int = 0) -> bytes:
        self.recv_calls += 1
        raise AssertionError("pre-dispatch 503 не должен читать сокет")


def test_send_overloaded_503_perf() -> None:
    sock = _MockSocket()
    tracker = ConnectionTracker()
    budget = AdmissionBudget(BridgeIOConfig(admission_limit=8))
    samples: list[float] = []
    started = time.perf_counter()
    for _ in range(1000):
        before = time.perf_counter()
        send_overloaded_503(sock, ("127.0.0.1", 12345), lambda _: None, tracker, budget)
        samples.append((time.perf_counter() - before) * 1000)
    elapsed_ms = (time.perf_counter() - started) * 1000
    samples.sort()
    p99_ms = samples[int(0.99 * (len(samples) - 1))]
    assert elapsed_ms < 200, f"1000 отказов заняли {elapsed_ms:.3f} ms"
    assert p99_ms <= 2.0, f"p99={p99_ms:.3f} ms"
    assert sock.recv_calls == 0
    assert len(sock.sent) == 1000
    assert sock.sent[0].startswith(b"HTTP/1.1 503 Service Unavailable\r\n")


def test_module_has_no_io_imports() -> None:
    tree = ast.parse(_MODULE.read_text(encoding="utf-8"))
    forbidden = {"os", "sys", "socket", "pathlib", "tempfile"}
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.add((node.module or "").split(".")[0])
    assert found.isdisjoint(forbidden)
    assert len(_MODULE.read_text(encoding="utf-8").splitlines()) <= 120
