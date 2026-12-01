"""Regression tests for header-safe SSE keepalives in stdio_resident_delta."""

from __future__ import annotations

import io
from types import SimpleNamespace

from adapters.stdio_resident_delta import _emulate_tools_setup
from core.backend_adapter import TurnContext


def _adapter() -> SimpleNamespace:
    return SimpleNamespace(_config=SimpleNamespace(max_turn_output_bytes=65536))


def test_keepalive_disabled_when_nonstream_writer_is_none() -> None:
    wfile = io.BytesIO()
    handler = SimpleNamespace(wfile=wfile, _headers_already_sent=False, _client_write_dead=False)
    ctx = TurnContext(model="m", effort="low", prompt="hi", emulate_tools=True, handler=handler)
    routed, _val, keepalive = _emulate_tools_setup(_adapter(), ctx, None)
    assert keepalive is None
    assert routed is not None
    assert routed("content", "hello") is True
    assert wfile.getvalue() == b""


def test_keepalive_noops_before_http_headers_sent() -> None:
    wfile = io.BytesIO()
    handler = SimpleNamespace(wfile=wfile, _headers_already_sent=False, _client_write_dead=False)
    ctx = TurnContext(model="m", effort="low", prompt="hi", emulate_tools=True, handler=handler)
    _routed, _val, keepalive = _emulate_tools_setup(_adapter(), ctx, lambda _k, _v: True)
    assert keepalive is not None
    assert keepalive() is True
    assert wfile.getvalue() == b""


def test_keepalive_emits_after_headers_and_stops_when_client_dead() -> None:
    wfile = io.BytesIO()
    handler = SimpleNamespace(wfile=wfile, _headers_already_sent=True, _client_write_dead=False)
    ctx = TurnContext(model="m", effort="low", prompt="hi", emulate_tools=True, handler=handler)
    _routed, _val, keepalive = _emulate_tools_setup(_adapter(), ctx, lambda _k, _v: True)
    assert keepalive is not None
    assert keepalive() is True
    assert wfile.getvalue() == b": keepalive\n\n"
    handler._client_write_dead = True
    assert keepalive() is False


def test_keepalive_returns_false_on_broken_pipe() -> None:
    class _BrokenWfile:
        def write(self, _data: bytes) -> int:
            raise BrokenPipeError("gone")

        def flush(self) -> None:
            pass

    handler = SimpleNamespace(wfile=_BrokenWfile(), _headers_already_sent=True, _client_write_dead=False)
    ctx = TurnContext(model="m", effort="low", prompt="hi", emulate_tools=True, handler=handler)
    _routed, _val, keepalive = _emulate_tools_setup(_adapter(), ctx, lambda _k, _v: True)
    assert keepalive is not None
    assert keepalive() is False
