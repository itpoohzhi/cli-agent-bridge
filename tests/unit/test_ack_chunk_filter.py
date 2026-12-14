"""Служебные ACK не попадают в reasoning, разбиение дельт не влияет на результат."""
from __future__ import annotations

import importlib.util
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

LEAKS = (
    "ACK CHUNK 1/2 (nonce=d901bcee2ce1) buffered. Waiting for chunk 2/2.",
    "ACK CHUNK 1/3 (nonce=6bb5771938d0)...",
    "ACK_CHUNK 1/3 nonce=d61284fe9138",
    "ACK 1/3 nonce=0786abcd",
    "[BRIDGE_CHUNK 1/2 BUFFER_ONLY nonce=abc]",
)
NORMAL = (
    "Рассмотрим chunk и ACK в технической дискуссии.",
    "ACK 1/3 без служебного nonce.",
    "ACK CHUNK 1/2 (nonce отсутствует).",
    "Пример: ACK 1/3 nonce=0786abcd в документации.",
    "[BRIDGE_CHUNK 1/2 EXECUTE nonce=abc]",
    "ACK", "ACK CHUNK 1/", "", "  обычный текст\nещё строка\n",
)


@pytest.mark.parametrize("text", LEAKS)
def test_service_ack_is_removed_for_every_split(text: str) -> None:
    from core.ack_chunk_filter import AckChunkReasoningFilter, filter_ack_chunk_reasoning

    assert filter_ack_chunk_reasoning(text) == ""
    for split in range(len(text) + 1):
        stream = AckChunkReasoningFilter()
        assert stream.feed(text[:split]) + stream.feed(text[split:]) + stream.finish() == ""
    stream = AckChunkReasoningFilter()
    assert "".join(stream.feed(char) for char in text) + stream.finish() == ""


@pytest.mark.parametrize("text", NORMAL)
def test_normal_reasoning_is_preserved_for_every_split(text: str) -> None:
    from core.ack_chunk_filter import AckChunkReasoningFilter, filter_ack_chunk_reasoning

    assert filter_ack_chunk_reasoning(text) == text
    for split in range(len(text) + 1):
        stream = AckChunkReasoningFilter()
        assert stream.feed(text[:split]) + stream.feed(text[split:]) + stream.finish() == text


def test_normal_text_is_forwarded_without_waiting_for_newline() -> None:
    from core.ack_chunk_filter import AckChunkReasoningFilter

    stream = AckChunkReasoningFilter()
    assert stream.feed("Обычный reasoning без перевода строки") == "Обычный reasoning без перевода строки"
    assert stream.feed(" и продолжение") == " и продолжение"
    assert stream.finish() == ""


def test_active_nonce_restricts_suppression_and_handles_shared_prefix() -> None:
    from core.ack_chunk_filter import AckChunkReasoningFilter, filter_ack_chunk_reasoning

    text = "ACK 1/3 nonce=abcdef"
    assert filter_ack_chunk_reasoning(text, {"abc"}) == text
    assert filter_ack_chunk_reasoning(text, set()) == text
    assert filter_ack_chunk_reasoning(text, {"abcdef"}) == ""
    stream = AckChunkReasoningFilter({"abc"})
    assert stream.feed("ACK 1/3 nonce=abc") == ""
    assert stream.feed("def\n") == text + "\n"


@pytest.mark.parametrize("ack", LEAKS)
def test_mixed_lines_and_final_partial_header(ack: str) -> None:
    from core.ack_chunk_filter import AckChunkReasoningFilter

    text = "Сначала мысль.\n" + ack + "\nСледующая мысль.\nACK"
    stream = AckChunkReasoningFilter()
    assert "".join(stream.feed(c) for c in text) + stream.finish() == (
        "Сначала мысль.\nСледующая мысль.\nACK"
    )


@pytest.fixture(scope="module")
def bridge() -> Any:
    path = Path(__file__).resolve().parents[2] / "bridges/agy-bridge/server.py"
    spec = importlib.util.spec_from_file_location("agy_ack_filter_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("text", (*LEAKS, *NORMAL))
def test_sqlite_snapshots_and_transcript_final_use_filtered_offsets(bridge: Any, text: str) -> None:
    emitted: list[str] = []

    def emit(idx: int, delta: str, delivered: Callable[[], None] | None) -> bool:
        emitted.append(delta)
        if delivered is not None:
            delivered()
        return True

    plan = bridge._TurnPlan()
    plan.mode = "LIVE"
    tail = bridge._TranscriptTail(emit, threading.Event(), threading.Event(), False, plan)
    state = tail._state(0)
    for end in range(1, len(text) + 1):
        tail._apply_snapshot(0, state, text[:end])
        if text in LEAKS:
            assert emitted == []
    tail._apply_final(0, text)
    expected = "" if text in LEAKS else text
    assert "".join(emitted) == expected
    assert state.delivered_len == len(expected)
    assert state.final_len == len(text)
    assert not state.diverged
    tail._apply_final(1, "Следующий настоящий шаг.")
    assert "".join(emitted) == expected + "Следующий настоящий шаг."
