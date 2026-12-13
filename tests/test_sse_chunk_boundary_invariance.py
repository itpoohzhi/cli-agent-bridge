"""F-FSM-I2: инвариантность перехвата SSE error-кадров к границам чанков."""
from __future__ import annotations

import json
import random
from typing import Any

import pytest

from core.refusal_policy import UpstreamStreamRefusal
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope, semantic_frame
from core.request_retry_sink import RequestAttemptSink

ERROR_BODY = {"error": {"message": "upstream unavailable", "type": "upstream_api_error", "code": "route_refused"}}
ERROR_JSON = json.dumps(ERROR_BODY).encode()
ERROR_FRAME = b"event: error\ndata: " + ERROR_JSON + b"\n\n"
ERROR_FRAME_CRLF = b"event: error\r\ndata: " + ERROR_JSON + b"\r\n\r\n"
PROTO_FRAME = b'data: {"id": "c2", "choices": [{"index": 0, "delta": {}}]}\n\n'
CONTENT_FRAME = b'data: {"id": "c1", "choices": [{"index": 0, "delta": {"content": "hi"}}]}\n\n'
KEEPALIVE = b": keepalive\n\n"
DONE_FRAME = b"data: [DONE]\n\n"
SEED = 20261211


def _chunked(stream: bytes, mode: str) -> list[bytes]:
    if mode == "whole":
        return [stream]
    if mode == "byte":
        return [stream[i : i + 1] for i in range(len(stream))]
    if mode == "seven":
        return [stream[i : i + 7] for i in range(0, len(stream), 7)]
    if mode == "seeded":
        rng = random.Random(SEED)
        pieces: list[bytes] = []
        pos = 0
        while pos < len(stream):
            size = rng.randint(1, 13)
            pieces.append(stream[pos : pos + size])
            pos += size
        return pieces
    raise AssertionError(mode)


class _Sink:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        pass

    def write(self, data: bytes) -> None:
        self.writes.append(bytes(data))


class _ScannerScope:
    """Скоп, у которого предкоммитное окно никогда не закрывается."""

    content_committed = False


def _scan_refusal(stream: bytes, mode: str) -> tuple[Any, ...] | None:
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    for piece in _chunked(stream, mode):
        try:
            sink._stream_failure(piece)  # noqa: SLF001 - прямой контракт сканера
        except UpstreamStreamRefusal as exc:
            return (exc.status_code, exc.error_code, exc.error_type, bytes(exc.response_body))
    return None


@pytest.mark.parametrize("mode", ["whole", "byte", "seven", "seeded"])
def test_scan_chunk_boundary_invariance(mode: str) -> None:
    stream = KEEPALIVE + PROTO_FRAME + KEEPALIVE + ERROR_FRAME + DONE_FRAME
    reference = _scan_refusal(stream, "whole")
    assert reference == (
        502, "route_refused", "upstream_api_error", json.dumps(ERROR_BODY).encode(),
    )
    assert _scan_refusal(stream, mode) == reference


@pytest.mark.parametrize(
    "cut",
    [
        len(b"event: error\n"),
        len(b"event: error\ndata: "),
        len(b"event: error\ndata: ") + 5,
        len(ERROR_FRAME) - 3,
    ],
)
def test_scan_error_frame_split_between_writes(cut: int) -> None:
    head, tail = ERROR_FRAME[:cut], ERROR_FRAME[cut:]
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    with pytest.raises(UpstreamStreamRefusal):
        sink._stream_failure(head)  # noqa: SLF001
        sink._stream_failure(tail)  # noqa: SLF001


def test_scan_crlf_split_across_writes() -> None:
    cut = len(b"event: error") + 1
    head, tail = ERROR_FRAME_CRLF[:cut], ERROR_FRAME_CRLF[cut:]
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    with pytest.raises(UpstreamStreamRefusal) as exc_info:
        sink._stream_failure(head)  # noqa: SLF001
        sink._stream_failure(tail)  # noqa: SLF001
    assert exc_info.value.error_code == "route_refused"


def test_scan_keepalive_between_frame_halves() -> None:
    head, tail = ERROR_FRAME[: len(b"event: error\n")], ERROR_FRAME[len(b"event: error\n") :]
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    with pytest.raises(UpstreamStreamRefusal):
        sink._stream_failure(head)  # noqa: SLF001
        sink._stream_failure(KEEPALIVE)  # noqa: SLF001
        sink._stream_failure(tail)  # noqa: SLF001


def test_scan_eof_tail_is_drained_as_final_frame() -> None:
    unterminated = b"event: error\ndata: " + ERROR_JSON + b"\n"
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    sink._stream_failure(unterminated)  # noqa: SLF001
    with pytest.raises(UpstreamStreamRefusal) as exc_info:
        sink._drain_scan_tail()
    assert exc_info.value.error_type == "upstream_api_error"


def _pipeline_outcome(pieces: list[bytes]) -> dict[str, Any]:
    inner = _Sink()
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    sink = RequestAttemptSink(inner, scope)
    sink.start(200, [("Content-Type", "text/event-stream")])
    refusal = None
    for piece in pieces:
        try:
            sink.write(piece)
        except UpstreamStreamRefusal as exc:
            refusal = (exc.status_code, exc.error_code, exc.error_type, bytes(exc.response_body))
            break
    return {
        "refusal": refusal,
        "writes": b"".join(inner.writes),
        "committed": scope.content_committed,
        "semantic": sink.semantic,
    }


def _frame_groups(frames: list[bytes], mode: str) -> list[bytes]:
    if mode == "whole":
        return [b"".join(frames)]
    if mode == "per-frame":
        return list(frames)
    if mode == "per-pair":
        return [b"".join(frames[i : i + 2]) for i in range(0, len(frames), 2)]
    if mode == "seeded-groups":
        rng = random.Random(SEED)
        groups: list[bytes] = []
        i = 0
        while i < len(frames):
            size = rng.randint(1, 3)
            groups.append(b"".join(frames[i : i + size]))
            i += size
        return groups
    raise AssertionError(mode)


@pytest.mark.parametrize("mode", ["whole", "per-frame", "per-pair", "seeded-groups"])
def test_pipeline_frame_regrouping_invariance(mode: str) -> None:
    frames = [KEEPALIVE, PROTO_FRAME, KEEPALIVE, ERROR_FRAME, DONE_FRAME]
    reference = _pipeline_outcome(_frame_groups(frames, "whole"))
    assert reference["refusal"] == (
        502, "route_refused", "upstream_api_error", json.dumps(ERROR_BODY).encode(),
    )
    assert reference["committed"] is False
    assert reference["semantic"] is False
    regrouped = _pipeline_outcome(_frame_groups(frames, mode))
    # Время форвардинга keepalive зависит от склейки чанков (pending-семантика),
    # инвариантны исход отказа и состояние коммита.
    assert regrouped["refusal"] == reference["refusal"]
    assert regrouped["committed"] == reference["committed"]
    assert regrouped["semantic"] == reference["semantic"]


def test_pipeline_standalone_keepalives_forward_immediately() -> None:
    outcome = _pipeline_outcome([KEEPALIVE, PROTO_FRAME, KEEPALIVE, ERROR_FRAME])
    assert outcome["writes"] == KEEPALIVE + KEEPALIVE


def test_pipeline_content_commit_disables_refusal_scan() -> None:
    stream = CONTENT_FRAME + ERROR_FRAME
    outcome = _pipeline_outcome([CONTENT_FRAME, ERROR_FRAME])
    assert outcome["refusal"] is None
    assert outcome["committed"] is True
    assert outcome["writes"] == stream


def test_semantic_frame_documented_facts() -> None:
    multi_line_frame = (
        b"data: {\n"
        b'data:   "id": "c2",\n'
        b'data:   "choices": [{"index": 0, "delta": {}}]\n'
        b"data: }\n\n"
    )
    assert semantic_frame(multi_line_frame) is True
    assert semantic_frame(PROTO_FRAME) is False
    assert semantic_frame(CONTENT_FRAME) is True
    assert semantic_frame(b"") is False
    assert semantic_frame(KEEPALIVE) is False
    assert semantic_frame(DONE_FRAME) is False
    assert semantic_frame(b"event: error\n\n") is True


class _CommittedScope(_ScannerScope):
    content_committed = True


def test_drain_tail_ignored_when_content_committed() -> None:
    sink = RequestAttemptSink(_Sink(), _CommittedScope())  # type: ignore[arg-type]
    sink._scan_tail = ERROR_FRAME.rstrip(b"\n")  # noqa: SLF001
    assert sink._drain_scan_tail() is None  # noqa: SLF001
    assert sink._scan_tail == b""  # noqa: SLF001


MULTILINE_CRLF_ERROR = b'data: {"error":\r\ndata: {"code":"x","message":"boom"}}\r\n\r\n'


@pytest.mark.parametrize('mode', ['whole', 'crlf-cut', 'byte', 'seven', 'seeded'])
def test_multiline_crlf_error_boundary_invariance(mode: str) -> None:
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    cut = len(b'data: {"error":\r')
    pieces = ([MULTILINE_CRLF_ERROR[:cut], MULTILINE_CRLF_ERROR[cut:]]
              if mode == 'crlf-cut' else _chunked(MULTILINE_CRLF_ERROR, mode))
    with pytest.raises(UpstreamStreamRefusal) as info:
        for piece in pieces:
            sink._stream_failure(piece)
    assert info.value.error_code == 'x'
    assert json.loads(info.value.response_body)['error']['message'] == 'boom'


def test_split_crlf_does_not_finish_multiline_frame() -> None:
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    sink._stream_failure(b'data: {"error":\r')
    sink._stream_failure(b'\n')
    assert sink._scan_tail == b'data: {"error":\n'
    with pytest.raises(UpstreamStreamRefusal) as info:
        sink._stream_failure(b'data: {"code":"x","message":"boom"}}\r\n\r\n')
    assert info.value.error_code == 'x'


def test_unterminated_large_frame_has_bounded_linear_scan(monkeypatch) -> None:
    import time

    from core.refusal_error_view import MAX_REFUSAL_BODY_PARSE_BYTES

    monkeypatch.delenv('BRIDGE_SSE_SCAN_MAX_FRAME_BYTES', raising=False)
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    started = time.monotonic()
    for _ in range((4 * 1024 * 1024) // 256):
        sink._stream_failure(b'x' * 256)
        assert len(sink._scan_buf) <= MAX_REFUSAL_BODY_PARSE_BYTES
    elapsed = time.monotonic() - started
    assert sink._scan_overflow is True
    assert elapsed < 2.0
    with pytest.raises(UpstreamStreamRefusal) as info:
        sink._stream_failure(b'\n\n' + ERROR_FRAME)
    assert info.value.error_code == 'route_refused'
    assert sink._scan_overflow is False


@pytest.mark.parametrize('limit', [8, 32])
def test_scan_frame_limit_env_override(monkeypatch, limit: int) -> None:
    monkeypatch.setenv('BRIDGE_SSE_SCAN_MAX_FRAME_BYTES', str(limit))
    sink = RequestAttemptSink(_Sink(), _ScannerScope())  # type: ignore[arg-type]
    sink._stream_failure(b'x' * limit)
    assert len(sink._scan_buf) == limit
    assert sink._scan_overflow is False
    sink._stream_failure(b'x')
    assert sink._scan_overflow is True
    assert len(sink._scan_buf) <= 1
    sink._drain_scan_tail()
    assert sink._scan_overflow is False
    assert sink._scan_tail == b''


@pytest.mark.parametrize('raw', ['', 'garbage', '0', '-1'])
def test_scan_frame_limit_invalid_env_falls_back(monkeypatch, raw: str) -> None:
    from core.refusal_error_view import MAX_REFUSAL_BODY_PARSE_BYTES
    from core.request_retry_sink import _max_scan_frame_bytes

    monkeypatch.setenv('BRIDGE_SSE_SCAN_MAX_FRAME_BYTES', raw)
    assert _max_scan_frame_bytes() == MAX_REFUSAL_BODY_PARSE_BYTES


@pytest.mark.parametrize('mode', ['whole', 'byte', 'seven', 'seeded'])
def test_overflow_recovers_at_crlf_boundary(monkeypatch, mode: str) -> None:
    monkeypatch.setenv('BRIDGE_SSE_SCAN_MAX_FRAME_BYTES', '128')
    stream = b'x' * 256 + b'\r\n\r\n' + MULTILINE_CRLF_ERROR
    result = _scan_refusal(stream, mode)
    assert result is not None
    assert result[1] == 'x'
    assert json.loads(result[3])['error']['message'] == 'boom'
