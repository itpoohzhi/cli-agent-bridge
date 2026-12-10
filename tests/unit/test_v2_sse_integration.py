"""Регрессии терминального состояния и буфера координатора SSE."""

import pytest

from core.stream_resilience_runtime import EarlyCommitSinkCoordinator, StreamResilienceConfig
from core.v2_sse import DEFAULT_MAX_EVENT_BYTES, SseOutcome


class Sink:
    def __init__(self, writable: bool = True) -> None:
        self.frames: list[bytes] = []
        self.writable = writable

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        pass

    def write(self, data: bytes) -> bool:
        self.frames.append(data)
        return self.writable


@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"\r\r"])
def test_done_cuts_same_chunk_and_later_bytes(ending: bytes) -> None:
    expected = b": keepalive" + ending + b"data: [DONE]" + ending
    raw = expected + b'data: {"extra":1}' + ending + b"garbage"
    for size in range(1, len(raw) + 1):
        sink = Sink()
        coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
        for offset in range(0, len(raw), size):
            coordinator.emit_chunk(raw[offset : offset + size])
        assert b"".join(sink.frames) == expected
        assert coordinator.emit_chunk(b"data: late\n\n") is False
        assert coordinator.write_keepalive() is False


@pytest.mark.parametrize("size", [1, 1024, 100_000])
@pytest.mark.parametrize("line", [b"x", b"data: x\n", b": keepalive\r\n"])
def test_frame_buffer_limit_is_terminal(size: int, line: bytes) -> None:
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    raw = line * 100_000
    for offset in range(0, len(raw), size):
        ok = coordinator.emit_chunk(raw[offset : offset + size])
        assert len(coordinator._frames._wire_pending) <= DEFAULT_MAX_EVENT_BYTES
        if not ok:
            break
    else:
        pytest.fail("Лимит незавершённого кадра не сработал")
    assert sink.frames == []
    assert coordinator.emit_chunk(b"\n\ndata: [DONE]\n\n") is False
    assert coordinator.write_keepalive() is False


def test_frame_exactly_at_wire_limit_is_forwarded() -> None:
    raw = b":x\n" * ((DEFAULT_MAX_EVENT_BYTES - 4) // 3) + b":x\n\n"
    assert len(raw) == DEFAULT_MAX_EVENT_BYTES
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    assert coordinator.emit_chunk(raw)
    assert b"".join(sink.frames) == raw


@pytest.mark.parametrize("keepalive", [False, True])
def test_false_write_cancels_coordinator(keepalive: bool) -> None:
    sink = Sink(writable=False)
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    assert (coordinator.write_keepalive() if keepalive else coordinator.emit_chunk(b"data: x\n\n")) is False
    assert coordinator.cancelled
    assert coordinator.emit_chunk(b"data: late\n\n") is False
    assert coordinator.write_keepalive() is False
    assert len(sink.frames) == 1


def test_done_on_final_piece_does_not_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = Sink()
    coordinator = EarlyCommitSinkCoordinator(sink, StreamResilienceConfig())
    frames = coordinator._frames
    original = frames._feed_wire_piece

    def feed_piece(piece: bytes) -> bool:
        if piece:
            return original(piece)
        # Финальный (хвостовой) кусок завершает поток маркером [DONE].
        frames._outcome = SseOutcome.DONE
        return False

    monkeypatch.setattr(frames, "_feed_wire_piece", feed_piece)
    assert coordinator.emit_chunk(b"data: x\n\n") is True
    assert frames.done and frames.terminal
    assert coordinator.cancelled is False
    assert sink.frames == [b"data: x\n\n"]
