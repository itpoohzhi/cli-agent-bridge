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
from claude_rate_limit import parse_claude_rate_limit  # noqa: E402 # pyright: ignore[reportMissingImports]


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


@pytest.mark.parametrize("reset,retry", [(1700000120, 120), (1700000000, 0), (None, 0)])
@pytest.mark.parametrize("stream", [False, True])
def test_error_body_and_http_headers(bridge: ModuleType, reset: object, retry: int, stream: bool) -> None:
    out = _out(reset)
    error = bridge.Handler._error_body(out)
    assert error["code"] == 429 and error["type"] == "rate_limit_error"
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


@pytest.mark.parametrize("reset,retry", [(1700000120, "120"), (1700000000, None)])
@pytest.mark.parametrize("stream", [False, True])
def test_http_send_wire(bridge: ModuleType, reset: int, retry: str | None, stream: bool) -> None:
    out = _out(reset)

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
    assert json.loads(body)["error"]["type"] == "rate_limit_error"
