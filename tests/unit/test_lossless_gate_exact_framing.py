"""Регрессии точного pre-SSE допуска с учётом JSON и обёрток чанков."""

from __future__ import annotations

import json

import pytest

from core.lossless_chunk_framing import (
    FLAG_CHUNK_FRAMING,
    count_exact_framed_chunks,
    iter_framed_ndjson_frames,
    unwrap_framed_chunk_text,
)
from core.lossless_chunker import ChunkLimitExceededError, estimate_min_frames
from core.lossless_contracts import LosslessLimits
from core.lossless_gate import GateAction, evaluate_delivery_gate


def _poc_prompt(scale: int = 1) -> str:
    # Размер POC-03; переводы строк дают дополнительный JSON-overhead.
    raw_bytes = 1_437_735 * scale
    escapes = 1_000 * scale
    return "x" * (raw_bytes - escapes) + "\n" * escapes


@pytest.mark.parametrize("scale,max_chunks", [(1, 16), (2, 32)])
def test_poc_overflow_rejected_before_sse(
    monkeypatch: pytest.MonkeyPatch, scale: int, max_chunks: int
) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "1")
    prompt = _poc_prompt(scale)
    limits = LosslessLimits(max_chunks=max_chunks)
    assert len(prompt.encode("utf-8")) == 1_437_735 * scale
    assert estimate_min_frames(len(prompt.encode("utf-8"))) == max_chunks

    decision = evaluate_delivery_gate(prompt, limits)

    assert decision.action is GateAction.REJECT
    assert decision.http_status == 413
    assert decision.estimated_frames == max_chunks + 1
    assert decision.receipt is not None
    assert decision.receipt.truncated is False
    assert decision.receipt.delivered_bytes == 0
    assert decision.receipt.chunk_count == max_chunks + 1


@pytest.mark.parametrize("framed", [False, True])
def test_json_escaping_overflow_rejected(
    monkeypatch: pytest.MonkeyPatch, framed: bool
) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "1" if framed else "0")
    prompt = '"\\\nЖ' * 280_000
    limits = LosslessLimits(max_chunks=16)
    assert estimate_min_frames(len(prompt.encode("utf-8"))) <= limits.max_chunks

    decision = evaluate_delivery_gate(prompt, limits)

    assert decision.action is GateAction.REJECT
    assert decision.http_status == 413
    assert decision.receipt is not None
    assert decision.receipt.to_wire_dict()["truncated"] is False
    with pytest.raises(ChunkLimitExceededError):
        _ = list(
            iter_framed_ndjson_frames(prompt, max_chunks=16, framing_enabled=framed)
        )


def test_framed_overflow_has_typed_backward_compatible_error() -> None:
    with pytest.raises(ChunkLimitExceededError) as caught:
        _ = list(
            iter_framed_ndjson_frames(
                _poc_prompt(), max_chunks=16, framing_enabled=True
            )
        )

    assert isinstance(caught.value, ValueError)
    assert caught.value.estimated_chunks == 17
    assert caught.value.max_chunks == 16


def test_seventeen_frames_allowed_with_larger_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "1")
    prompt = _poc_prompt()
    decision = evaluate_delivery_gate(prompt, LosslessLimits(max_chunks=32))
    frames = list(
        iter_framed_ndjson_frames(prompt, max_chunks=32, framing_enabled=True)
    )

    assert decision.action is GateAction.DELIVER_CHUNKED
    assert decision.http_status == 200
    assert decision.estimated_frames == len(frames) == 17
    assert (
        "".join(
            unwrap_framed_chunk_text(
                json.loads(frame.ndjson_bytes)["message"]["content"][0]["text"]
            )
            for frame in frames
        )
        == prompt
    )


def test_framing_kill_switch_preserves_unframed_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "0")
    prompt = _poc_prompt()
    decision = evaluate_delivery_gate(prompt, LosslessLimits(max_chunks=16))
    frames = list(
        iter_framed_ndjson_frames(prompt, max_chunks=16, framing_enabled=False)
    )

    assert decision.action is GateAction.DELIVER_CHUNKED
    assert decision.estimated_frames == len(frames) == 16


def test_marker_overhead_alone_can_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "1")
    prompt = "x" * 1_440_000
    assert estimate_min_frames(len(prompt)) == 16
    decision = evaluate_delivery_gate(prompt, LosslessLimits(max_chunks=16))
    assert decision.action is GateAction.REJECT
    assert decision.estimated_frames == 17


@pytest.mark.parametrize("framed", [False, True])
@pytest.mark.parametrize("tool_emulation", [False, True])
@pytest.mark.parametrize("prompt", ["", '"\\\nЖ🚀\x00' * 400])
def test_exact_counter_matches_sender(
    prompt: str, framed: bool, tool_emulation: bool
) -> None:
    count = count_exact_framed_chunks(
        prompt,
        safe_frame_bytes=512,
        max_chunks=64,
        nonce="n-42",
        framing_enabled=framed,
        tool_emulation=tool_emulation,
    )
    frames = list(
        iter_framed_ndjson_frames(
            prompt,
            safe_frame_bytes=512,
            max_chunks=64,
            nonce="n-42",
            framing_enabled=framed,
            tool_emulation=tool_emulation,
        )
    )
    assert count == len(frames)
    assert all(len(frame.ndjson_bytes) <= 512 for frame in frames)
    decision = evaluate_delivery_gate(
        prompt,
        LosslessLimits(safe_frame_bytes=512, max_chunks=64),
        nonce="n-42",
        framing_enabled=framed,
        tool_emulation=tool_emulation,
    )
    assert decision.http_status == 200
    assert decision.estimated_frames == count


@pytest.mark.parametrize("framed", [False, True])
def test_explicit_gate_framing_overrides_environment(
    monkeypatch: pytest.MonkeyPatch, framed: bool
) -> None:
    monkeypatch.setenv(FLAG_CHUNK_FRAMING, "0" if framed else "1")
    decision = evaluate_delivery_gate(
        _poc_prompt(),
        LosslessLimits(max_chunks=16),
        framing_enabled=framed,
    )
    assert decision.action is (
        GateAction.REJECT if framed else GateAction.DELIVER_CHUNKED
    )
    assert decision.estimated_frames == (17 if framed else 16)


@pytest.mark.parametrize("max_chunks", [1, 2])
def test_framing_overhead_checked_even_when_raw_single_frame_fits(
    max_chunks: int,
) -> None:
    decision = evaluate_delivery_gate(
        "x" * 90_000,
        LosslessLimits(max_chunks=max_chunks),
        framing_enabled=True,
    )
    assert decision.action is (
        GateAction.REJECT if max_chunks == 1 else GateAction.DELIVER_CHUNKED
    )
    assert decision.estimated_frames == 2
