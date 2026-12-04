"""Регрессии дочитывания EOF после SSE [DONE]."""

from __future__ import annotations

import io
import json
import math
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


def _limits(*, eof_drain_timeout_s: float = 0.05) -> PassthroughLimits:
    return PassthroughLimits(
        eof_drain_timeout_s=eof_drain_timeout_s,
        heartbeat_interval_s=30.0,
        poll_interval_s=0.005,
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
