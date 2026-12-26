"""L1: сканер подавленного хвоста — ни один вызов не теряется молча (B-05)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from itertools import combinations

import pytest

from core.tool_post_call_policy import (
    PostCallContext,
    PostCallDecision,
    PostCallEvent,
    PostCallFSM,
    PostCallState,
)
from core.tool_post_call_tail import (
    DEFAULT_TOOL_OPEN_MARKERS,
    PostCallTailScanner,
    TailScanResult,
    split_orphan_remainder,
)

_OPEN, _CLOSE = "<tool_call>", "</tool_call>"
_BLOCKS = ((_OPEN, _CLOSE), ("<invoke ", "</invoke>"))
_C1 = _OPEN + '{"name": "read_file", "arguments": {"path": "src/a.py"}}' + _CLOSE
_C2 = _OPEN + '{"name": "write_file", "arguments": {"path": "src/b.py", "content": "x"}}' + _CLOSE
_C2_INVOKE = '<invoke name="write_file"><parameter name="path">b.py</parameter></invoke>'
_ORPHAN = "ok " + _CLOSE + " tail "
_PAYLOAD = _C1 + _ORPHAN + _C2
_PAYLOADS = ((_PAYLOAD, _C2), (_C1 + _ORPHAN + _C2_INVOKE, _C2_INVOKE))
_CELLS = [(cutoff, tail_scan) for cutoff in (False, True) for tail_scan in (False, True)]


class _Driver:
    """Модель подключения сканера к потоку: решения принимает настоящий `PostCallFSM`."""

    def __init__(self, cutoff: bool, tail_scan: bool) -> None:
        self.cutoff = cutoff
        self.tail_scan = tail_scan
        self.state = PostCallState.ACTIVE
        self.scanner = PostCallTailScanner()
        self.buf = ""
        self.calls: list[str] = []

    def feed(self, chunk: str) -> None:
        if self.state is PostCallState.POST_CALL_SUPPRESSED:
            self._scan(chunk)
        elif self.state is PostCallState.ACTIVE:
            self.buf += chunk
            self._drain()

    def _decide(self, event: PostCallEvent) -> PostCallDecision:
        ctx = PostCallContext(self.cutoff, True, False, False, len(self.calls), self.tail_scan)
        decision = PostCallFSM.decide(self.state, event, ctx)
        self.state = decision.next_state
        return decision

    def _scan(self, text: str) -> None:
        result = self.scanner.feed(text)
        if result.found and not self._decide(PostCallEvent.TOOL_OPEN).raise_parse_error:
            self.buf = result.reopen_text
            self._drain()

    def _drain(self) -> None:
        while self.state is PostCallState.ACTIVE and self.buf:
            if self.buf.startswith(_CLOSE):
                self._orphan()
                return
            if not self._consume_non_orphan():
                return

    def _consume_non_orphan(self) -> bool:
        block = next((pair for pair in _BLOCKS if self.buf.startswith(pair[0])), None)
        if block is not None:
            end = self.buf.find(block[1])
            if end < 0:
                return False
            cut = end + len(block[1])
            self.calls.append(self.buf[:cut])
            self.buf = self.buf[cut:]
            return True
        if any(tag.startswith(self.buf) for tag in (_CLOSE, _OPEN, _BLOCKS[1][0])):
            return False
        start = self.buf.find("<", 1)
        self.buf = self.buf[start:] if start > 0 else ""
        return True

    def _orphan(self) -> None:
        if not self._decide(PostCallEvent.ORPHAN_TOOL_CLOSE).drop_silently:
            return
        # Остаток забирается ДО очистки буфера, иначе вызов из того же чанка пропадёт.
        remainder = split_orphan_remainder(self.buf, _CLOSE)
        self.buf = ""
        self._scan(remainder)


def _assert_no_silent_loss(chunks: list[str], second: str) -> None:
    for cutoff, tail_scan in _CELLS:
        driver = _Driver(cutoff, tail_scan)
        for chunk in chunks:
            driver.feed(chunk)
        label = (cutoff, tail_scan, chunks)
        if cutoff and tail_scan:
            assert driver.calls == [_C1, second], label
            assert driver.state is PostCallState.ACTIVE, label
        else:
            assert driver.calls == [_C1], label
            assert driver.state is PostCallState.FAILED, label


def _cut(payload: str, points: tuple[int, ...]) -> list[str]:
    edges = (0, *points, len(payload))
    return [payload[a:b] for a, b in zip(edges, edges[1:])]


@pytest.mark.parametrize(("payload", "second"), _PAYLOADS)
def test_every_two_chunk_split(payload: str, second: str) -> None:
    splits = range(1, len(payload))
    assert len(splits) >= 167
    for index in splits:
        _assert_no_silent_loss(_cut(payload, (index,)), second)


@pytest.mark.parametrize("step", [*range(1, 12), 13])
@pytest.mark.parametrize(("payload", "second"), _PAYLOADS)
def test_multi_chunk_steps(payload: str, second: str, step: int) -> None:
    chunks = _cut(payload, tuple(range(step, len(payload), step)))
    assert "".join(chunks) == payload
    _assert_no_silent_loss(chunks, second)


@pytest.mark.parametrize(("payload", "second"), _PAYLOADS)
@pytest.mark.parametrize("tag", [_OPEN, _CLOSE, "<invoke "])
def test_tag_straddles(payload: str, second: str, tag: str) -> None:
    starts = [i for i in range(len(payload)) if payload.startswith(tag, i)]
    for start in starts:
        inside = range(max(1, start), min(len(payload), start + len(tag) + 1))
        for points in combinations(inside, 2):
            _assert_no_silent_loss(_cut(payload, points), second)


@pytest.mark.parametrize("marker", DEFAULT_TOOL_OPEN_MARKERS)
def test_marker_recovered_at_every_split(marker: str) -> None:
    text = "noise " + marker + "body"
    for index in range(1, len(text)):
        scanner = PostCallTailScanner()
        first = scanner.feed(text[:index])
        if first.found:
            assert first.reopen_text + text[index:] == marker + "body"
            continue
        second = scanner.feed(text[index:])
        assert second == TailScanResult(True, marker + "body", marker, False)


def test_earliest_marker_wins_and_window_resets() -> None:
    scanner = PostCallTailScanner()
    result = scanner.feed('a <invoke x> b <tool_call>')
    assert result.marker == "<invoke "
    assert result.reopen_text == "<invoke x> b <tool_call>"
    assert not scanner.feed("plain").found
    assert not scanner.feed("<tool_").found
    scanner.reset()
    assert not scanner.feed("call>").found


@pytest.mark.parametrize("tail", ["<tool_", "<t", "<i", "<tool_call", "<invoke"])
def test_eof_partial_marker(tail: str) -> None:
    scanner = PostCallTailScanner()
    for char in "text " + tail:
        assert not scanner.feed(char).found
    assert scanner.finish() == TailScanResult(False, "", "", True)
    assert scanner.finish().incomplete_at_eof is False


@pytest.mark.parametrize("text", ["a <", "<", "", "done", "<t> closed", "<tool_ and more"])
def test_eof_lone_lt_or_plain_text_is_complete(text: str) -> None:
    scanner = PostCallTailScanner()
    _ = scanner.feed(text)
    assert scanner.finish() == TailScanResult(False, "", "", False)


def test_quoted_call_in_prose_is_never_silent() -> None:
    prose = "Формат такой: `<tool_call>` и JSON внутри."
    result = PostCallTailScanner().feed(prose)
    assert result.found and result.reopen_text.startswith(_OPEN)
    driver = _Driver(cutoff=True, tail_scan=False)
    driver.feed(_C1 + _ORPHAN + prose)
    assert driver.state is PostCallState.FAILED
    assert driver.calls == [_C1]


@pytest.mark.parametrize(
    ("buf", "expected"),
    [(_CLOSE + " tail", " tail"), ("x" + _CLOSE, ""), ("</tool_", ""), (_CLOSE, ""), ("", "")],
)
def test_split_orphan_remainder(buf: str, expected: str) -> None:
    assert split_orphan_remainder(buf, _CLOSE) == expected


@pytest.mark.parametrize("chunk_size", [1 << 20, 4096, 7])
def test_overlap_stays_bounded(chunk_size: int) -> None:
    text = ("a < b <tool <invoke> " * 50_000)[: 1 << 20]
    assert len(text) == 1 << 20
    scanner = PostCallTailScanner()
    limit = max(len(marker) for marker in DEFAULT_TOOL_OPEN_MARKERS) - 1
    for start in range(0, len(text), chunk_size):
        assert not scanner.feed(text[start : start + chunk_size]).found
        overlap: object = getattr(scanner, "_overlap")
        assert isinstance(overlap, str) and len(overlap) <= limit


def test_single_char_marker_keeps_no_overlap() -> None:
    scanner = PostCallTailScanner(("#",))
    assert not scanner.feed("abc").found
    assert getattr(scanner, "_overlap") == ""


@pytest.mark.parametrize("markers", [(), ("",), ("<tool_call>", "")])
def test_invalid_markers_are_rejected(markers: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        _ = PostCallTailScanner(markers)


def test_result_is_immutable() -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(PostCallTailScanner().feed("x"), "found", True)
