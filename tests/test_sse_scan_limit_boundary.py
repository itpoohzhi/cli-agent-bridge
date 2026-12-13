"""Регрессии предела SSE-кадра при разбиении LF/CRLF и EOF."""
from __future__ import annotations

# pyright: reportPrivateUsage=false

import json

import pytest

from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink

ERROR_BODY = {"error": {"code": "route_refused", "type": "upstream_api_error"}}
FRAME = b"data: " + json.dumps(ERROR_BODY).encode()
PROTO_FRAME = b'data: {"choices": [{"index": 0, "delta": {}}]}\n\n'


def _sink(monkeypatch: pytest.MonkeyPatch, limit: int) -> RequestAttemptSink:
    monkeypatch.setenv("BRIDGE_SSE_SCAN_MAX_FRAME_BYTES", str(limit))
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    return RequestAttemptSink(object(), scope)


def _pieces(frame: bytes, mode: str) -> list[bytes]:
    if mode == "whole":
        return [frame + b"\n\n"]
    if mode == "split-lf":
        return [frame + b"\n", b"\n"]
    if mode == "split-crlf":
        return [frame + b"\r\n\r", b"\n"]
    if mode == "per-crlf":
        return [frame + b"\r\n", b"\r\n"]
    return [bytes([byte]) for byte in frame + b"\n\n"]


@pytest.mark.parametrize("mode", ["whole", "split-lf", "byte", "split-crlf", "per-crlf"])
@pytest.mark.parametrize("spare", [0, 1])
def test_error_frame_at_limit(
    monkeypatch: pytest.MonkeyPatch, mode: str, spare: int,
) -> None:
    sink = _sink(monkeypatch, len(FRAME) + spare)
    with pytest.raises(UpstreamStreamRefusal) as info:
        for piece in _pieces(FRAME, mode):
            sink._stream_failure(piece)
    refusal = info.value
    assert (refusal.status_code, refusal.error_code, refusal.error_type) == (
        502, "route_refused", "upstream_api_error",
    )
    assert refusal.response_body == json.dumps(ERROR_BODY).encode()
    assert sink._scan_overflow is False


@pytest.mark.parametrize("suffix", [b"", b"\n", b"\r\n", b"\r\n\r"])
def test_error_frame_at_limit_eof(monkeypatch: pytest.MonkeyPatch, suffix: bytes) -> None:
    sink = _sink(monkeypatch, len(FRAME))
    sink._stream_failure(FRAME + suffix)
    with pytest.raises(UpstreamStreamRefusal) as info:
        sink._drain_scan_tail()
    assert info.value.response_body == json.dumps(ERROR_BODY).encode()


@pytest.mark.parametrize("mode", ["whole", "split-lf", "byte", "split-crlf", "per-crlf"])
def test_error_frame_over_limit(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    sink = _sink(monkeypatch, len(FRAME) - 1)
    for piece in _pieces(FRAME, mode):
        sink._stream_failure(piece)
    sink._drain_scan_tail()
    assert sink._scan_tail == b""
    assert sink.scope.content_committed is False


@pytest.mark.parametrize("suffix", [b"", b"\n"])
def test_oversized_injected_eof_tail(monkeypatch: pytest.MonkeyPatch, suffix: bytes) -> None:
    sink = _sink(monkeypatch, len(FRAME) - 1)
    sink._scan_tail = FRAME + suffix
    sink._drain_scan_tail()
    assert sink._scan_tail == b""


def test_non_delimiter_after_limit_overflows(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _sink(monkeypatch, len(FRAME))
    sink._stream_failure(FRAME + b"\n")
    assert sink._scan_overflow is False
    sink._stream_failure(b"x")
    assert sink._scan_overflow is True


def test_protocol_frame_skips_json_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _sink(monkeypatch, len(PROTO_FRAME))

    def forbidden_loads(_payload: bytes) -> object:
        pytest.fail("Non-error SSE frame must skip json.loads")

    monkeypatch.setattr(json, "loads", forbidden_loads)
    sink._stream_failure(PROTO_FRAME)
    assert sink._scan_tail == b""
