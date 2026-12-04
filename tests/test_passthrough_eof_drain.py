"""Регрессии дочитывания EOF после SSE [DONE]."""

from __future__ import annotations

import http.client
import io
import json
import math
import select
import socket
import time
from typing import Any

import pytest

import adapters.passthrough_adapter as passthrough
from adapters.passthrough_adapter import (
    PassthroughAdapter,
    PassthroughLimits,
    _TimedSseReader,
    relay_sse,
)
from core.liveness_signals import LivenessWindow, WindowSpec
from core.nonstream_aggregator import drain_reader_eof
from core.passthrough_types import iter_sse_events

_CONTENT = (
    b'data: {"id":"1","model":"m","choices":[{"index":0,'
    b'"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
)
_DONE = b"data: [DONE]\n"


def _limits(
    *, eof_drain_timeout_s: float = 0.05, poll_interval_s: float = 0.005
) -> PassthroughLimits:
    return PassthroughLimits(
        eof_drain_timeout_s=eof_drain_timeout_s,
        heartbeat_interval_s=30.0,
        poll_interval_s=poll_interval_s,
        reader_join_timeout_s=0.02,
    )


class _SocketReader:
    """Минимальный socket-backed владелец fp без состояния HTTPResponse.begin."""

    def __init__(self, sock: socket.socket) -> None:
        self.fp = sock.makefile("rb")

    def readline(self, limit: int) -> bytes:
        return self.fp.readline(limit)

    def close(self) -> None:
        self.fp.close()


def _chunk(data: bytes) -> bytes:
    return f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n"


def _prebuffered_chunked_response() -> tuple[
    socket.socket, socket.socket, http.client.HTTPResponse
]:
    """Весь chunked-ответ уже в BufferedReader, а raw fd keep-alive не читаем."""
    upstream, feed = socket.socketpair()
    response = http.client.HTTPResponse(upstream)
    feed.sendall(
        b"HTTP/1.1 200 OK\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"Connection: keep-alive\r\n\r\n"
        + _chunk(_CONTENT + b"\n")
        + _chunk(_DONE + b"\n")
        + b"0\r\n\r\n"
    )
    response.begin()
    assert response.fp is not None
    response.fp.peek()
    ready, _, _ = select.select([upstream], [], [], 0)
    assert ready == []
    return upstream, feed, response


def test_relay_sse_drains_eof_after_done() -> None:
    """После [DONE] relay_sse дочитывает хвостовую пустую строку и EOF."""
    lines = iter([_CONTENT, b"\n", _DONE, b"\n", b""])
    consumed: list[bytes] = []

    def readline(_limit: int) -> bytes:
        line = next(lines, b"")
        consumed.append(line)
        return line

    outcome = relay_sse(
        readline,
        lambda _frame: None,
        tool_schemas=None,
        limits=_limits(),
    )

    assert outcome.done is True
    assert consumed[-1] == b""


def test_eof_drain_timeout_bounds_stalled_upstream() -> None:
    """Открытый сокет без хвоста после [DONE] ограничен отдельным timeout."""
    upstream, feed = socket.socketpair()
    source = _SocketReader(upstream)
    reader = _TimedSseReader(
        source.readline, lambda _frame: None, _limits(), math.inf
    )
    try:
        feed.sendall(_CONTENT + b"\n" + _DONE + b"\n")
        for _raw, data in iter_sse_events(reader.readline, 16 * 1024):
            if data is not None and data.strip() == "[DONE]":
                break

        started = time.monotonic()
        assert reader.drain_eof(0.05) is False
        elapsed = time.monotonic() - started
        assert elapsed < 0.5
    finally:
        reader.close()
        source.close()
        upstream.close()
        feed.close()
    assert reader.thread.is_alive() is False


def test_drain_eof_consumes_prebuffered_keepalive_tail() -> None:
    """F-001/F-013: userspace-хвост читается без readiness raw keep-alive fd."""
    upstream, feed, response = _prebuffered_chunked_response()
    reader = _TimedSseReader(
        response.readline, lambda _frame: None, _limits(eof_drain_timeout_s=0.3), math.inf
    )
    try:
        for _raw, data in iter_sse_events(reader.readline, 16 * 1024):
            if data is not None and data.strip() == "[DONE]":
                break

        started = time.monotonic()
        assert reader.drain_eof(0.3) is True
        assert time.monotonic() - started < 0.1
        assert response.chunk_left is None
        assert reader.stop_event.is_set() is False
    finally:
        reader.close()
        response.close()
        upstream.close()
        feed.close()


def test_drain_eof_cancels_partial_line_without_thread_leak() -> None:
    """F-002: timeout будит readline незавершённой строки и поток завершается."""
    upstream, feed = socket.socketpair()
    source = _SocketReader(upstream)
    reader = _TimedSseReader(
        source.readline, lambda _frame: None, _limits(), math.inf
    )
    try:
        feed.sendall(_CONTENT + b"\n" + _DONE + b"\n")
        for _raw, data in iter_sse_events(reader.readline, 16 * 1024):
            if data is not None and data.strip() == "[DONE]":
                break
        feed.sendall(b"incomplete")

        started = time.monotonic()
        assert reader.drain_eof(0.05) is False
        reader.close()
        assert time.monotonic() - started < 0.25
        assert reader.thread.is_alive() is False
    finally:
        reader.close()
        feed.close()
        source.close()
        upstream.close()


def test_drain_eof_waits_past_poll_interval_up_to_full_timeout() -> None:
    """F-012/F-009: poll_interval_s не обрезает общий бюджет ожидания EOF."""
    def readline(_limit: int) -> bytes:
        time.sleep(0.09)
        return b""

    reader = _TimedSseReader(
        readline,
        lambda _frame: None,
        _limits(eof_drain_timeout_s=0.3, poll_interval_s=0.03),
        math.inf,
    )
    try:
        assert reader.drain_eof(0.3) is True
    finally:
        reader.close()


def test_nonstream_aggregate_consumes_real_chunked_eof_without_monkeypatch() -> None:
    """F-003: реальный non-stream путь дочитывает chunked EOF до возврата JSON."""
    upstream, feed, response = _prebuffered_chunked_response()
    adapter = PassthroughAdapter.__new__(PassthroughAdapter)
    adapter.config = {}
    adapter.limits = _limits(eof_drain_timeout_s=0.3)
    window = LivenessWindow(WindowSpec(1.0, 1.0, 1.0, internal_stream=True))
    try:
        body = adapter._read_agg_once(response, window, [0])

        assert json.loads(body)["choices"][0]["message"]["content"] == "ok"
        assert response.chunk_left is None
    finally:
        response.close()
        upstream.close()
        feed.close()


def test_eof_drain_zero_timeout_disables_drain() -> None:
    """Нулевой env сохраняется и не вызывает drain; отрицательный clamped в ноль."""
    for raw in ("0", "0.0"):
        limits = PassthroughLimits.from_env(
            {"BRIDGE_SSE_EOF_DRAIN_TIMEOUT_S": raw}
        )
        assert limits.eof_drain_timeout_s == 0.0

    class Reader:
        def drain_eof(self, _timeout_s: float) -> bool:
            raise AssertionError("drain_eof не должен вызываться при нулевом timeout")

    assert drain_reader_eof(Reader(), 0.0) is False
    disabled = PassthroughLimits.from_env(
        {"BRIDGE_SSE_EOF_DRAIN_TIMEOUT_S": "-1"}
    )
    assert disabled.eof_drain_timeout_s == 0.0


def test_nonstream_aggregate_drains_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-stream агрегация вызывает drain до возврата собранного JSON."""
    calls: list[float] = []

    def drain(reader: Any, timeout_s: float) -> bool:
        calls.append(timeout_s)
        return True

    monkeypatch.setattr(passthrough, "drain_reader_eof", drain)
    adapter = PassthroughAdapter.__new__(PassthroughAdapter)
    adapter.config = {}
    adapter.limits = _limits()
    window = LivenessWindow(
        WindowSpec(1.0, 1.0, 1.0, internal_stream=True)
    )

    body = adapter._read_agg_once(
        io.BytesIO(_CONTENT + b"\n" + _DONE + b"\n"),  # type: ignore[arg-type]
        window,
        [0],
    )

    assert calls == [0.05]
    assert json.loads(body)["choices"][0]["message"]["content"] == "ok"


def test_default_eof_drain_timeout_matches_measured_ssot() -> None:
    """Дефолт соответствует измеренному хвосту live :9882 с запасом 2.5x."""
    assert PassthroughLimits().eof_drain_timeout_s == 0.3
