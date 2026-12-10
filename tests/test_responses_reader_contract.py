"""Границы SSE-фреймов, UTF-8 и повторяемость чистого перехода."""

from __future__ import annotations

import io
import json
import random

import pytest

from core.passthrough_types import UpstreamBodyTooLarge, iter_sse_events
from core.responses_sse_transcoder import ResponsesSseLineReader, _State, _step


class _FragmentedRaw(io.RawIOBase):
    def __init__(self, data: bytes, sizes: list[int]) -> None:
        super().__init__()
        self.data = io.BytesIO(data)
        self.sizes = iter(sizes)

    def readable(self) -> bool:
        return True

    def readinto(self, target: bytearray) -> int:
        part = self.data.read(min(len(target), next(self.sizes, len(target))))
        target[: len(part)] = part
        return len(part)


def test_utf8_and_json_escapes_across_transport_chunks() -> None:
    text = 'Ответ 😀 "quoted" \\ slash'
    payload = (
        b"event: response.output_text.delta\r\n"
        + ('data: {"delta": ' + json.dumps(text, ensure_ascii=False) + "}\r\n\r\n").encode()
        + b'event: response.output_text.delta\r\ndata: {"delta":"\\uD83D\\uDE00"}\r\n\r\n'
        + b'event: response.completed\r\ndata: {"response": {}}\r\n\r\n'
    )
    rng = random.Random(127)
    outputs: list[bytes] = []
    for sizes in (
        [len(payload)],
        [1] * len(payload),
        [7] * len(payload),
        [rng.randint(1, 13) for _ in payload],
    ):
        with io.BufferedReader(_FragmentedRaw(payload, sizes)) as raw:
            reader = ResponsesSseLineReader(raw.readline, "m")
            output = b"".join(iter(reader.readline, b""))
            outputs.append(output)
            events = [
                json.loads(line[6:])
                for line in output.splitlines()
                if line.startswith(b"data: {")
            ]
            assert events[1]["choices"][0]["delta"]["content"] == text
            assert events[2]["choices"][0]["delta"]["content"] == "😀"
    assert all(output == outputs[0] for output in outputs)


def test_multiline_data_unknown_events_and_terminal_deduplication() -> None:
    raw = io.BytesIO(
        b': ping\n\nevent: response.output_text.delta\ndata: {"delta":\ndata: "yes"}\n\n'
        b"event: response.completed\ndata: {}\n\n"
        + b"event: response.completed\ndata: {}\n\n"
    )
    reader = ResponsesSseLineReader(raw.readline)
    output = b"".join(iter(reader.readline, b""))
    assert b'"content": "yes"' in output
    assert output.count(b"data: [DONE]") == 1


def test_ignored_frames_do_not_accumulate_in_chat_parser() -> None:
    frame = (
        b'event: response.output_item.added\ndata: {"item":{"type":"reasoning"}}\n\n'
    )
    reader = ResponsesSseLineReader(io.BytesIO(frame * 100).readline)
    events = list(iter_sse_events(reader.readline, 200))
    assert len(events) == 100 and all(data is None for _, data in events)


def test_reader_obeys_existing_frame_limit() -> None:
    reader = ResponsesSseLineReader(io.BytesIO(b"data: " + b"x" * 100).readline)
    with pytest.raises(UpstreamBodyTooLarge):
        reader.readline(20)


def test_transition_is_repeatable_and_does_not_mutate_input() -> None:
    state = _State(model="m")
    event = {"delta": "text"}
    first = _step(state, "response.output_text.delta", event)
    assert first == _step(state, "response.output_text.delta", event)
    assert state == _State(model="m") and event == {"delta": "text"}


@pytest.mark.parametrize("data", [b"null", b"[]", b'"ok"', b"5"])
@pytest.mark.parametrize("prefix", [b"", b"event: ping\n"])
def test_non_object_keepalive_preserves_stream(data: bytes, prefix: bytes) -> None:
    reader = ResponsesSseLineReader(
        io.BytesIO(
            prefix + b"data: " + data + b"\n\n"
            b'data: {"type":"response.output_text.delta","delta":"yes"}\n\n'
            b'data: {"type":"response.completed","response":{}}\n\n'
        ).readline
    )
    if prefix:
        assert reader.readline().startswith(b":")
    assert reader.readline().startswith(b":")
    assert reader.readline() == b"\n"
    output = b"".join(iter(reader.readline, b""))
    chunks = [
        json.loads(line[6:]) for line in output.splitlines() if line.startswith(b"data: {")
    ]
    assert all("error" not in chunk for chunk in chunks)
    assert chunks[1]["choices"][0]["delta"]["content"] == "yes"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert output.count(b"data: [DONE]") == 1


def test_malformed_mapping_is_terminal_reader_error() -> None:
    reader = ResponsesSseLineReader(
        io.BytesIO(
            b'data: {"type":"response.completed","response":{"output":"x"}}\n\n'
            b'data: {"type":"response.output_text.delta","delta":"ignored"}\n\n'
            b'data: {"type":"response.completed","response":{}}\n\n'
        ).readline
    )
    output = b"".join(iter(reader.readline, b""))
    chunks = [
        json.loads(line[6:]) for line in output.splitlines() if line.startswith(b"data: {")
    ]
    assert len(chunks) == 1
    assert chunks[0]["error"]["code"] == "upstream_invalid_response"
    assert output.count(b"data: [DONE]") == 1
