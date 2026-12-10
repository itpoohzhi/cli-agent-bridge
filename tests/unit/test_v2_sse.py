"""Тесты ``core.v2_sse``: инвариантность к chunks, [DONE] (B-05), лимиты, EOF."""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest

from core.v2_sse import (
    DEFAULT_MAX_EVENT_BYTES,
    DEFAULT_MAX_LINE_BYTES,
    ENV_MAX_EVENT_BYTES,
    ENV_MAX_LINE_BYTES,
    SseEvent,
    SseFrameFsm,
    SseLimits,
    SseOutcome,
)

Splitter = Callable[[bytes], list[bytes]]


def _whole(data: bytes) -> list[bytes]:
    return [data]


def _by_size(size: int) -> Splitter:
    def split(data: bytes) -> list[bytes]:
        return [data[i : i + size] for i in range(0, len(data), size)]

    return split


def _random(seed: int) -> Splitter:
    def split(data: bytes) -> list[bytes]:
        rng = random.Random(seed)
        chunks, pos = [], 0
        while pos < len(data):
            step = rng.randint(1, 12)
            chunks.append(data[pos : pos + step])
            pos += step
        return chunks

    return split


def _run(
    chunks: list[bytes], limits: SseLimits | None = None
) -> tuple[list[SseEvent], SseFrameFsm]:
    fsm = SseFrameFsm(limits)
    events: list[SseEvent] = []
    for chunk in chunks:
        events.extend(fsm.feed(chunk))
    fsm.finish()
    return events, fsm


SPLITTERS: list[tuple[str, Splitter]] = [
    ("whole", _whole),
    ("1-byte", _by_size(1)),
    ("7-byte", _by_size(7)),
    *[(f"random-seed-{seed}", _random(seed)) for seed in range(25)],
]

PAYLOADS: list[tuple[str, bytes, list[str]]] = [
    (
        "lf-done-then-extra",
        b'data: {"a":1}\n\ndata: [DONE]\n\ndata: {"extra":1}\n\ndata: [DONE]\n\n',
        ['{"a":1}', "[DONE]"],
    ),
    (
        "crlf-done-then-extra",
        b'data: {"a":1}\r\n\r\ndata: [DONE]\r\n\r\ndata: {"extra":1}\r\n\r\n',
        ['{"a":1}', "[DONE]"],
    ),
    (
        "cr-only-done-then-extra",
        b'data: x\r\rdata: [DONE]\r\rdata: {"extra":1}\r\r',
        ["x", "[DONE]"],
    ),
    (
        "utf8-multibyte",
        'data: {"t":"привет, мир 😀 日本語"}\n\ndata: [DONE]\n\n'.encode(),
        ['{"t":"привет, мир 😀 日本語"}', "[DONE]"],
    ),
    (
        "multiline-data-comment-event",
        b": ping\nevent: msg\ndata: a\ndata: b\n\ndata: [DONE]\n\n",
        ["a\nb", "[DONE]"],
    ),
]


@pytest.mark.parametrize("splitter_name,splitter", SPLITTERS, ids=[s[0] for s in SPLITTERS])
@pytest.mark.parametrize("name,payload,expected", PAYLOADS, ids=[p[0] for p in PAYLOADS])
def test_chunk_boundary_invariance(
    name: str,
    payload: bytes,
    expected: list[str],
    splitter_name: str,
    splitter: Splitter,
) -> None:
    """Результат не зависит от разбиения потока на chunks."""
    events, fsm = _run(splitter(payload))
    assert [e.data for e in events] == expected
    assert sum(e.is_done for e in events) == 1  # повторный [DONE] не эмитится
    assert fsm.done is True
    assert fsm.outcome is SseOutcome.DONE
    assert fsm.finish() is SseOutcome.DONE
    reference, _ = _run(_whole(payload))
    assert events == reference


def test_event_fields_and_last_event_id() -> None:
    events, _ = _run([b"id: 7\nevent: delta\ndata: x\n\ndata: y\n\n"])
    assert events == [
        SseEvent(data="x", event="delta", id="7"),
        SseEvent(data="y", event="", id="7"),
    ]


def test_event_without_data_is_not_dispatched() -> None:
    events, fsm = _run([b"event: noop\n\n: keepalive\n\n"])
    assert events == []
    assert fsm.outcome is SseOutcome.EOF_CLEAN


@pytest.mark.parametrize("sep", [b"\n\n", b"\r\n\r\n"], ids=["lf", "crlf"])
def test_done_ignores_trailing_bytes_in_same_chunk(sep: bytes) -> None:
    fsm = SseFrameFsm()
    events = fsm.feed(b"data: [DONE]" + sep + b'data: {"extra":1}' + sep + b"garbage")
    assert [e.data for e in events] == ["[DONE]"]
    assert fsm.done
    assert fsm.terminal
    assert not hasattr(fsm, "retry_allowed")


def test_done_ignores_later_chunks_and_second_done() -> None:
    fsm = SseFrameFsm()
    assert [e.data for e in fsm.feed(b"data: [DONE]\n\n")] == ["[DONE]"]
    assert fsm.feed(b"data: [DONE]\n\n") == []
    assert fsm.feed(b'data: {"extra":1}\n\n') == []
    assert fsm.feed(b"\xff\xfe" * 100_000) == []  # даже мусор / сверх лимитов
    assert fsm.finish() is SseOutcome.DONE


def test_done_with_unterminated_trailing_garbage_is_still_done() -> None:
    _, fsm = _run([b"data: [DONE]\n\ndata: unterminated-tail"])
    assert fsm.outcome is SseOutcome.DONE


def test_limit_after_done_is_ignored() -> None:
    limits = SseLimits(max_line_bytes=16, max_event_bytes=64)
    events, fsm = _run([b"data: [DONE]\n\n" + b"x" * 1000], limits)
    assert [e.data for e in events] == ["[DONE]"]
    assert fsm.outcome is SseOutcome.DONE


# ---- EOF -------------------------------------------------------------------


@pytest.mark.parametrize(
    "tail",
    [b"data: par", b"data: x\n", b"data: [DONE]\n", b"data: [DONE]", b"event: e\n"],
    ids=["partial-line", "event-no-blank", "done-no-blank-lf", "done-no-eol", "event-name"],
)
def test_eof_before_done_with_pending_buffer_is_incomplete(tail: bytes) -> None:
    events, fsm = _run([b'data: {"a":1}\n\n', tail])
    assert [e.data for e in events] == ['{"a":1}']
    assert fsm.finish() is SseOutcome.INCOMPLETE_STREAM
    assert fsm.terminal and not fsm.done
    assert not hasattr(fsm, "retry_allowed")


def test_eof_on_event_boundary_without_done_is_not_incomplete() -> None:
    _, fsm = _run([b"data: x\n\n"])
    assert fsm.finish() is SseOutcome.EOF_CLEAN


def test_eof_in_the_middle_of_crlf_pair() -> None:
    events, fsm = _run([b"data: x\r\n\r"])
    assert [e.data for e in events] == ["x"]
    assert fsm.finish() is SseOutcome.EOF_CLEAN


# ---- лимиты ----------------------------------------------------------------


def test_default_limits_are_16k_and_64k() -> None:
    limits = SseLimits()
    assert (limits.max_line_bytes, limits.max_event_bytes) == (16384, 65536)
    assert (DEFAULT_MAX_LINE_BYTES, DEFAULT_MAX_EVENT_BYTES) == (16 * 1024, 64 * 1024)


def test_line_exactly_at_limit_is_ok_and_one_over_is_exceeded() -> None:
    limit = DEFAULT_MAX_LINE_BYTES
    ok_line = b"data: " + b"a" * (limit - 6)
    events, fsm = _run([ok_line + b"\n\n"])
    assert len(events) == 1 and fsm.outcome is SseOutcome.EOF_CLEAN

    events, fsm = _run([ok_line + b"a\n\n"])
    assert events == []
    assert fsm.outcome is SseOutcome.SSE_LIMIT_EXCEEDED


@pytest.mark.parametrize("terminated", [True, False], ids=["with-eol", "no-eol"])
def test_line_limit_exceeded_by_default(terminated: bool) -> None:
    payload = b"data: " + b"a" * DEFAULT_MAX_LINE_BYTES + (b"\n\n" if terminated else b"")
    _, fsm = _run([payload])
    assert fsm.finish() is SseOutcome.SSE_LIMIT_EXCEEDED
    assert fsm.terminal


@pytest.mark.parametrize("splitter_name,splitter", SPLITTERS, ids=[s[0] for s in SPLITTERS])
def test_line_limit_is_chunk_invariant(splitter_name: str, splitter: Splitter) -> None:
    limits = SseLimits(max_line_bytes=32, max_event_bytes=1024)
    payload = b"data: ok\n\ndata: " + b"z" * 40 + b"\n\ndata: late\n\n"
    events, fsm = _run(splitter(payload), limits)
    assert [e.data for e in events] == ["ok"]
    assert fsm.outcome is SseOutcome.SSE_LIMIT_EXCEEDED


def test_event_limit_exceeded_by_many_small_lines() -> None:
    limits = SseLimits(max_line_bytes=64, max_event_bytes=256)
    payload = b"".join(b"data: %02d\n" % (i % 100) for i in range(100)) + b"\n"
    events, fsm = _run(_by_size(5)(payload), limits)
    assert events == []
    assert fsm.outcome is SseOutcome.SSE_LIMIT_EXCEEDED


def test_event_limit_counts_comments_too() -> None:
    limits = SseLimits(max_line_bytes=64, max_event_bytes=128)
    _, fsm = _run([b": keepalive-flood\n" * 20], limits)
    assert fsm.outcome is SseOutcome.SSE_LIMIT_EXCEEDED


def test_event_limit_resets_between_events() -> None:
    limits = SseLimits(max_line_bytes=64, max_event_bytes=64)
    one = b"data: " + b"x" * 40 + b"\n\n"
    events, fsm = _run([one * 10 + b"data: [DONE]\n\n"], limits)
    assert len(events) == 11
    assert fsm.done


def test_limit_exceeded_keeps_prior_events_and_is_terminal() -> None:
    limits = SseLimits(max_line_bytes=16, max_event_bytes=64)
    fsm = SseFrameFsm(limits)
    events = fsm.feed(b"data: a\n\ndata: " + b"q" * 50 + b"\n\n")
    assert [e.data for e in events] == ["a"]
    assert fsm.outcome is SseOutcome.SSE_LIMIT_EXCEEDED
    assert fsm.terminal and not fsm.done
    assert fsm.feed(b"data: [DONE]\n\n") == []  # терминал: вход игнорируется
    assert fsm.finish() is SseOutcome.SSE_LIMIT_EXCEEDED  # EOF не меняет исход


def test_limits_validation_and_env() -> None:
    with pytest.raises(ValueError):
        SseLimits(max_line_bytes=0)
    with pytest.raises(ValueError):
        SseLimits(max_event_bytes=-1)
    assert SseLimits.from_env({}) == SseLimits()
    env = {ENV_MAX_LINE_BYTES: "100", ENV_MAX_EVENT_BYTES: " 200 "}
    assert SseLimits.from_env(env) == SseLimits(100, 200)
    with pytest.raises(ValueError):
        SseLimits.from_env({ENV_MAX_LINE_BYTES: "abc"})


def test_large_stream_one_byte_chunks_completes() -> None:
    """Сквозной прогон ~200 KiB побайтово (регрессия на квадратичное сканирование)."""
    body = b"".join(b'data: {"i":%d}\n\n' % i for i in range(10_000))
    events, fsm = _run(_by_size(1)(body + b"data: [DONE]\n\n"))
    assert len(events) == 10_001
    assert fsm.done
