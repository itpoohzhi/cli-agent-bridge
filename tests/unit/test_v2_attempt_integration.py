"""Integration tests: TurnStreamAssembler terminal classification via classify_turn_result."""

from __future__ import annotations

import pytest

from adapters import stdio_resident_delta
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.turn_stream import TurnStreamAssembler
from core.v2_attempt import BridgeResult


def test_empty_terminal_without_content_yields_empty_result() -> None:
    assembler = TurnStreamAssembler()

    delta = assembler.process_chunk(DecodedChunk(is_terminal=True))

    assert delta.bridge_result == BridgeResult.EMPTY_RESULT
    assert assembler.bridge_result == BridgeResult.EMPTY_RESULT


def test_tool_only_turn_yields_success() -> None:
    assembler = TurnStreamAssembler()
    tool_calls = [{"id": "call-1", "function": {"name": "lookup"}}]

    _ = assembler.process_chunk(DecodedChunk(tool_calls=tool_calls))
    delta = assembler.process_chunk(DecodedChunk(is_terminal=True))

    assert delta.bridge_result == BridgeResult.SUCCESS
    assert assembler.bridge_result == BridgeResult.SUCCESS


def test_reasoning_only_turn_yields_success() -> None:
    assembler = TurnStreamAssembler()

    _ = assembler.process_chunk(DecodedChunk(reasoning="Checking inputs"))
    delta = assembler.process_chunk(DecodedChunk(is_terminal=True))

    assert delta.bridge_result == BridgeResult.SUCCESS
    assert assembler.bridge_result == BridgeResult.SUCCESS


def test_terminal_with_error_yields_failed() -> None:
    assembler = TurnStreamAssembler()

    _ = assembler.process_chunk(DecodedChunk(text="Partial answer"))
    delta = assembler.process_chunk(DecodedChunk(is_terminal=True, error="boom"))

    assert delta.bridge_result == BridgeResult.FAILED
    assert assembler.bridge_result == BridgeResult.FAILED


def test_bridge_result_is_none_before_terminal_chunk() -> None:
    assembler = TurnStreamAssembler()

    delta = assembler.process_chunk(DecodedChunk(text="Still streaming"))

    assert delta.bridge_result is None
    assert assembler.bridge_result is None


def test_finalize_classifies_eof_without_terminal_chunk() -> None:
    assembler = TurnStreamAssembler()
    _ = assembler.process_chunk(DecodedChunk(text="Partial answer"))
    assert assembler.bridge_result is None

    assert assembler.finalize() == BridgeResult.SUCCESS
    assert assembler.bridge_result == BridgeResult.SUCCESS


def test_finalize_empty_eof_yields_empty_result() -> None:
    assembler = TurnStreamAssembler()

    assert assembler.finalize() == BridgeResult.EMPTY_RESULT
    assert assembler.bridge_result == BridgeResult.EMPTY_RESULT


def test_finalize_keeps_terminal_classification() -> None:
    assembler = TurnStreamAssembler()
    _ = assembler.process_chunk(DecodedChunk(text="Answer"))
    _ = assembler.process_chunk(DecodedChunk(is_terminal=True, error="boom"))

    assert assembler.finalize() == BridgeResult.FAILED


@pytest.mark.parametrize("chunks,expected", [
    ([], BridgeResult.EMPTY_RESULT),
    ([DecodedChunk(text="Answer")], BridgeResult.SUCCESS),
    ([DecodedChunk(reasoning="Thinking")], BridgeResult.SUCCESS),
    ([DecodedChunk(tool_calls=[{"id": "call-1"}])], BridgeResult.SUCCESS),
    ([DecodedChunk(text="Partial"), DecodedChunk(error="boom")], BridgeResult.FAILED),
    ([DecodedChunk(is_terminal=True, error="boom")], BridgeResult.FAILED),
])
def test_production_stream_classifies_eof(monkeypatch, chunks, expected) -> None:
    assembler = TurnStreamAssembler()
    monkeypatch.setattr(stdio_resident_delta, "TurnStreamAssembler", lambda **kwargs: assembler)

    emitted = list(stdio_resident_delta.stream_assembled_deltas(iter(chunks)))

    assert len(emitted) == len(chunks)
    assert assembler.bridge_result is expected
    if chunks and chunks[0].text:
        assert emitted[0]["choices"][0]["delta"]["content"] == chunks[0].text
