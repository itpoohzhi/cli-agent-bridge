"""Quota parsing and both pre-commit HTTP response branches."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "bridges" / "claude-p-bridge"
sys.path.insert(0, str(BRIDGE))
from claude_rate_limit import RateLimitInfo, _reset_epoch, error_headers, parse_claude_rate_limit, rate_limit_error_body  # noqa: E402 # pyright: ignore[reportMissingImports]


@pytest.fixture()
def bridge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "dynamic.json"))
    spec = importlib.util.spec_from_file_location("claude_rate_test_server", BRIDGE / "server.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr("claude_rate_limit.time.time", lambda: 1700000000.0)
    return mod


def _out(reset: object) -> dict[str, Any]:
    return {"result": {"is_error": True, "api_error": "usage_limit_reached", "api_error_status": 429,
                       "api_error_params": {"rate_limit_info": {"status": "rejected", "resetsAt": reset}}}}


@pytest.mark.parametrize("reset", [1700000120, 1700000120000, datetime.fromtimestamp(1700000120, timezone.utc).isoformat()])
def test_reset_formats(reset: object) -> None:
    info = parse_claude_rate_limit(_out(reset), now_epoch=1700000000)
    assert info and info.retry_after_s == 120 and info.resets_at_epoch == 1700000120


@pytest.mark.parametrize("reset,retry", [(1700000120, 120), (1700000000, None), (1699999995, None), (None, None)])
@pytest.mark.parametrize("stream", [False, True])
def test_error_body_and_http_headers(bridge: ModuleType, reset: object, retry: int | None, stream: bool) -> None:
    out = _out(reset)
    error = bridge.Handler._error_body(out)
    assert error["code"] == 429 and error["type"] == "rate_limit_error"
    assert error.get("retry_after_s") == retry
    assert "retry_after_s" not in error if retry is None else type(error["retry_after_s"]) is int and retry > 0
    sent: list[Any] = []
    handler = SimpleNamespace(_error_body=bridge.Handler._error_body, _run_once=lambda *a: out,
                              _send=lambda *a, **kw: sent.append((a, kw)))
    if stream:
        bridge.Handler._finish_sse(handler, {}, out, None, SimpleNamespace(headers_sent=False), None)
    else:
        bridge.Handler._serve_json(handler, {})
    assert sent[0][0][0] == 429
    assert sent[0][1]["extra_headers"] == ({"Retry-After": str(retry)} if retry else None)


def test_ordinary_error_and_nonquota(bridge: ModuleType) -> None:
    out = {"result": {"is_error": True, "result": "ordinary failure"}}
    assert parse_claude_rate_limit(out) is None
    assert bridge.Handler._error_body(out) == {"message": "ordinary failure", "type": "claude_error", "code": 502}


@pytest.mark.parametrize("out,retry", [
    (_out(1700000120), "120"), (_out(1700000000), None), (_out(1699999995), None), (_out(None), None),
    ({"result": {"api_error": "overloaded"}}, None),
    ({"result": {"api_error_status": 429}}, None),
])
@pytest.mark.parametrize("stream", [False, True])
def test_http_send_wire(bridge: ModuleType, out: dict[str, Any], retry: str | None, stream: bool) -> None:
    error = rate_limit_error_body(out)
    assert error is not None and error["code"] == 429

    class Handler(bridge.Handler):
        def _run_once(self, *args: object) -> dict[str, Any]:
            return out

        def do_GET(self) -> None:
            if stream:
                self._finish_sse({}, out, None, SimpleNamespace(headers_sent=False), None)
            else:
                self._serve_json({})

    handler = object.__new__(Handler)
    handler.requestline, handler.request_version, handler.command = "GET / HTTP/1.1", "HTTP/1.1", "GET"
    handler.headers, handler.wfile = {}, io.BytesIO()
    handler.do_GET()
    head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    lines = head.decode().split("\r\n")
    assert lines[0].startswith("HTTP/1.1 429")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    assert headers.get("Retry-After") == retry
    wire_error = json.loads(body)["error"]
    assert wire_error["type"] == "rate_limit_error" and wire_error["code"] == 429
    assert wire_error.get("retry_after_s") == (int(retry) if retry else None)
    assert "retry_after_s" not in wire_error if retry is None else type(wire_error["retry_after_s"]) is int


@pytest.mark.parametrize("state", ["queue_timeout", "queue_wait_timeout"])
@pytest.mark.parametrize("stream", [False, True])
def test_queue_overload_http_wire(bridge: ModuleType, state: str, stream: bool) -> None:
    out = {"state": state}
    assert rate_limit_error_body(out) is None
    error = bridge.Handler._error_body(out)
    assert error["code"] == 503 and error["type"] == "overloaded"

    class Handler(bridge.Handler):
        def _run_once(self, *args: object) -> dict[str, Any]:
            return out

    handler = object.__new__(Handler)
    handler.requestline, handler.request_version, handler.command = "GET / HTTP/1.1", "HTTP/1.1", "GET"
    handler.headers, handler.wfile = {}, io.BytesIO()
    if stream:
        handler._finish_sse({}, out, None, SimpleNamespace(headers_sent=False), None)
    else:
        handler._serve_json({})
    head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    lines = head.decode().split("\r\n")
    assert lines[0].startswith("HTTP/1.1 503")
    assert dict(line.split(": ", 1) for line in lines[1:])["Retry-After"] == "1"
    assert json.loads(body)["error"] == error


@pytest.mark.parametrize("raw,expected", [
    (1796828400, 1796828400.0), (1796828400.25, 1796828400.25),
    ("1796828400", None), ("1796828400.25", None),
    (True, None), (False, None), ([], None), ("abc", None), (None, None),
    (float("nan"), None), (float("inf"), None),
])
def test_reset_epoch_boundaries(raw: object, expected: float | None) -> None:
    assert _reset_epoch(raw) == expected


@pytest.mark.parametrize("result", ["text", ["x"]])
def test_nonmapping_result(result: object) -> None:
    assert parse_claude_rate_limit({"result": result}) is None


@pytest.mark.parametrize("result,code", [
    ({"api_error_status": 429}, ""),
    ({"api_error": "usage_limit_reached"}, "usage_limit_reached"),
    ({"api_error": "rate_limit_exceeded"}, "rate_limit_exceeded"),
    ({"api_error": "overloaded"}, "overloaded"),
    ({"api_error_params": {"rate_limit_info": {"status": "rejected"}}}, ""),
    ({"is_error": False, "api_error_status": 429, "api_error": "usage_limit_reached"}, "usage_limit_reached"),
    ({"is_error": True, "api_error_status": 429, "api_error": ""}, ""),
    ({"is_error": True, "api_error": "rate_limit_exceeded"}, "rate_limit_exceeded"),
    ({"is_error": True, "api_error": "overloaded"}, "overloaded"),
    ({"is_error": False, "api_error_params": {"rate_limit_info": {"status": "rejected"}}}, ""),
])
def test_independent_quota_triggers(result: dict[str, Any], code: str) -> None:
    assert parse_claude_rate_limit({"result": result}, now_epoch=1700000000) == RateLimitInfo(
        code, 0, None, code or "upstream rate limit")


@pytest.mark.parametrize("result", [
    {}, {"is_error": False},
    {"is_error": True, "api_error_status": 500, "api_error": "other_error",
     "api_error_params": {"rate_limit_info": {"status": "allowed"}}},
])
def test_nonquota_flags(result: dict[str, Any]) -> None:
    assert parse_claude_rate_limit({"result": result}) is None


@pytest.mark.parametrize("reset,retry", [(1700000000.1, 1), (1700000000, 0), (1699999995, 0)])
def test_retry_rounding_and_body_fallback(monkeypatch: pytest.MonkeyPatch, reset: float, retry: int) -> None:
    monkeypatch.setattr("claude_rate_limit.time.time", lambda: 1700000000.0)
    info = parse_claude_rate_limit(_out(reset), now_epoch=1700000000)
    assert info is not None
    assert info.retry_after_s == retry
    assert info.resets_at_epoch == reset
    body = rate_limit_error_body(_out(reset))
    assert body is not None
    assert body.get("retry_after_s") == (retry or None)
    assert "retry_after_s" not in body if retry == 0 else type(body["retry_after_s"]) is int
    assert error_headers(body) == ({"Retry-After": "1"} if retry else None)


@pytest.mark.parametrize("message,stderr,code,expected", [
    ('<tool_call name="x">secret</tool_call>', "stderr", "overloaded", "upstream rate limit"),
    ("", "cli stderr limit", "overloaded", "cli stderr limit"),
    ("", "", "overloaded", "overloaded"),
    ("", "", "", "upstream rate limit"),
    ("quota message", "stderr", "overloaded", "quota message"),
])
def test_message_priority_and_sanitization(message: str, stderr: str, code: str, expected: str) -> None:
    result = {"is_error": True, "api_error_status": 429, "api_error": code, "result": message}
    info = parse_claude_rate_limit({"result": result, "err": stderr})
    assert info is not None and info.message == expected


@pytest.mark.parametrize("out", [{}, {"result": None}])
def test_no_rate_limit_body(out: dict[str, Any]) -> None:
    assert rate_limit_error_body(out) is None


@pytest.mark.parametrize("error,expected", [
    ({"retry_after_s": 1.2, "code": 502}, {"Retry-After": "2"}),
    ({"retry_after_s": 0.5, "code": 502}, {"Retry-After": "1"}),
    ({"retry_after_s": True, "code": 429}, None),
    ({"retry_after_s": float("inf"), "code": 429}, None),
    ({"retry_after_s": float("nan"), "code": 429}, None),
    ({"retry_after_s": 0, "code": 429}, None),
    ({"retry_after_s": -1, "code": 429}, None),
    ({"retry_after_s": "2", "code": 429}, None),
    ({"code": 429}, None),
    ({"retry_after_s": True, "code": 502}, None),
    ({"retry_after_s": float("inf"), "code": 502}, None),
    ({"retry_after_s": float("nan"), "code": 502}, None),
    ({"retry_after_s": 0, "code": 502}, None),
    ({"retry_after_s": -1, "code": 502}, None),
    ({"retry_after_s": "2", "code": 502}, None),
    ({"code": 503}, {"Retry-After": "1"}), ({"code": 502}, None),
])
def test_error_headers_boundaries(error: dict[str, Any], expected: dict[str, str] | None) -> None:
    assert error_headers(error) == expected
