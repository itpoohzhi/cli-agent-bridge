"""Регрессия предфильтра SSE error-кадров с Unicode-экранированным ключом error."""
from __future__ import annotations

# pyright: reportPrivateUsage=false

import json

import pytest

from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink

ESCAPED_ERROR_FRAME = b'data: {"\\u0065rror": {"code": "x", "type": "t", "message": "m"}}\n\n'
LITERAL_ERROR_FRAME = b'data: {"error": {"code": "x", "type": "t", "message": "m"}}\n\n'
NON_ERROR_FRAME = b'data: {"id": "c2"}\n\n'
ESCAPED_NON_ERROR_FRAME = b'data: {"\\u0069d": "c2"}\n\n'
EXPECTED_BODY = json.dumps({"error": {"code": "x", "type": "t", "message": "m"}}).encode()


def _new_sink() -> RequestAttemptSink:
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    return RequestAttemptSink(object(), scope)


def _chunks(frame: bytes, mode: str) -> list[bytes]:
    if mode == "whole":
        return [frame]
    if mode == "byte":
        return [frame[i : i + 1] for i in range(len(frame))]
    if mode == "split-mid":
        mid = len(frame) // 2
        return [frame[:mid], frame[mid:]]
    raise AssertionError(mode)


@pytest.mark.parametrize("mode", ["whole", "byte", "split-mid"])
def test_unicode_escaped_error_key_raises_stream_refusal(mode: str) -> None:
    assert b'"error"' not in ESCAPED_ERROR_FRAME
    assert b"\\u0065" in ESCAPED_ERROR_FRAME
    sink = _new_sink()
    with pytest.raises(UpstreamStreamRefusal) as info:
        for chunk in _chunks(ESCAPED_ERROR_FRAME, mode):
            sink._stream_failure(chunk)
    refusal = info.value
    assert (refusal.status_code, refusal.error_code, refusal.error_type) == (502, "x", "t")
    assert refusal.response_body == EXPECTED_BODY


def test_literal_error_key_still_raises_stream_refusal() -> None:
    sink = _new_sink()
    with pytest.raises(UpstreamStreamRefusal) as info:
        sink._stream_failure(LITERAL_ERROR_FRAME)
    refusal = info.value
    assert (refusal.status_code, refusal.error_code, refusal.error_type) == (502, "x", "t")
    assert refusal.response_body == EXPECTED_BODY


@pytest.mark.parametrize("frame", [NON_ERROR_FRAME, ESCAPED_NON_ERROR_FRAME])
def test_non_error_frames_do_not_raise(frame: bytes) -> None:
    sink = _new_sink()
    sink._stream_failure(frame)
    sink._drain_scan_tail()
    assert sink._scan_tail == b""
    assert sink.scope.content_committed is False


def test_plain_non_error_frame_skips_json_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _new_sink()

    def forbidden_loads(_payload: bytes) -> object:
        pytest.fail("Plain non-error SSE frame must skip json.loads")

    monkeypatch.setattr(json, "loads", forbidden_loads)
    sink._stream_failure(NON_ERROR_FRAME)
    assert sink._scan_tail == b""
