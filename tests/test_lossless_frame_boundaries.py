"""L1/L2 boundary tests for frame planning, chunk-boundary invariance, and bounded frame loop."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from typing import cast

import pytest

from core.lossless_chunk_framing import iter_framed_ndjson_frames, unwrap_framed_chunk_text
from core.lossless_chunker import encode_user_ndjson_frame, iter_ndjson_frames
from core.lossless_frame_plan import (
    build_capacity_from_plan,
    estimate_ndjson_frame_plan,
)
from core.lossless_transfer_runtime import (
    LosslessTransferCoordinator,
    is_bounded_lossless_transfer_enabled,
    reset_default_transfer_coordinator,
)
from core.lossless_transport_state import TransferPhase, compute_transport_upper_bound_s
from core.resident_capacity_envelope import CapacityEnvelope, CapacityKind

_TEST_SAFE_FRAME_BYTES = 128
_BOUNDED_FLAG_ENV = "BRIDGE_BOUNDED_LOSSLESS_TRANSFER_ENABLED"
_BOUNDED_FLAG_CFG = "bounded_lossless_transfer_enabled"


@pytest.fixture(autouse=True)
def _isolate_default_coordinator() -> Iterator[None]:
    """Reset process-wide coordinator before and after each test."""
    reset_default_transfer_coordinator()
    try:
        yield
    finally:
        reset_default_transfer_coordinator()


def _unit_wire_cost(unit: str) -> int:
    """Return exact JSON+UTF-8 byte cost added by one unit inside an NDJSON frame."""
    return len(encode_user_ndjson_frame(unit)) - len(encode_user_ndjson_frame(""))


def _build_boundary_texts(unit: str, max_chunks: int, safe_frame_bytes: int) -> tuple[str, str, str]:
    """Construct exact (N-1, N, N+1) frame texts for a character unit."""
    overhead = len(encode_user_ndjson_frame(""))
    unit_cost = _unit_wire_cost(unit)
    units_per_frame = (safe_frame_bytes - overhead) // unit_cost
    assert units_per_frame >= 1
    return (
        unit * (units_per_frame * (max_chunks - 1)),
        unit * (units_per_frame * max_chunks),
        unit * (units_per_frame * max_chunks + 1),
    )


def _slice_stream(data: bytes, mode: str) -> list[bytes]:
    """Slice raw byte stream across full, 1B, 7B, or deterministic random(42) boundaries."""
    if mode == "full":
        return [data]
    if mode == "1B":
        return [data[i : i + 1] for i in range(len(data))]
    if mode == "7B":
        return [data[i : i + 7] for i in range(0, len(data), 7)]
    if mode == "random42":
        rng = random.Random(42)
        pieces: list[bytes] = []
        pos = 0
        while pos < len(data):
            step = rng.randint(1, 13)
            pieces.append(data[pos : pos + step])
            pos += step
        return pieces
    raise AssertionError(f"unexpected slice mode: {mode}")


def _reassemble_ndjson_lines(pieces: list[bytes]) -> list[bytes]:
    """Reassemble complete newline-terminated NDJSON lines from arbitrary byte slices."""
    buf = bytearray()
    lines: list[bytes] = []
    for piece in pieces:
        buf.extend(piece)
        while (nl := buf.find(b"\n")) != -1:
            lines.append(bytes(buf[: nl + 1]))
            del buf[: nl + 1]
    assert len(buf) == 0
    return lines


def _extract_texts(lines: list[bytes]) -> list[str]:
    """Decode message text payload from each NDJSON user frame line."""
    texts: list[str] = []
    for raw in lines:
        obj = cast("dict[str, object]", json.loads(raw.decode("utf-8")))
        message = cast("dict[str, object]", obj["message"])
        content = cast("list[dict[str, object]]", message["content"])
        texts.append(str(content[0]["text"]))
    return texts


@pytest.mark.parametrize("max_chunks", [16, 32])
@pytest.mark.parametrize("unit", ["a", "я", "😀", '"', "\n"])
def test_estimate_plan_n_minus_1_n_n_plus_1_boundaries(max_chunks: int, unit: str) -> None:
    text_below, text_exact, text_over = _build_boundary_texts(
        unit, max_chunks, _TEST_SAFE_FRAME_BYTES
    )
    for text, expected_frames, expected_exceeds in (
        (text_below, max_chunks - 1, False),
        (text_exact, max_chunks, False),
        (text_over, max_chunks + 1, True),
    ):
        plan = estimate_ndjson_frame_plan(
            text,
            safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
            max_chunks=max_chunks,
            single_frame_encoder=encode_user_ndjson_frame,
        )
        assert plan.total_frames == expected_frames
        assert plan.raw_utf8_bytes == len(text.encode("utf-8"))
        assert plan.safe_frame_bytes == _TEST_SAFE_FRAME_BYTES
        assert plan.max_chunks == max_chunks
        assert plan.is_multi_chunk is (expected_frames > 1)
        assert plan.exceeds_limit is expected_exceeds


def test_estimate_plan_default_chunker_parity_within_limit() -> None:
    mixed = "Привет😀\"строка\"\n"
    text_15, text_16, _ = _build_boundary_texts("я", 16, _TEST_SAFE_FRAME_BYTES)
    for text in (mixed, text_15, text_16):
        with_default = estimate_ndjson_frame_plan(
            text, safe_frame_bytes=_TEST_SAFE_FRAME_BYTES, max_chunks=16
        )
        with_encoder = estimate_ndjson_frame_plan(
            text,
            safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
            max_chunks=16,
            single_frame_encoder=encode_user_ndjson_frame,
        )
        assert with_default == with_encoder


@pytest.mark.parametrize("max_chunks", [16, 32])
def test_build_capacity_from_plan_validation_and_envelope(max_chunks: int) -> None:
    text_below, text_exact, text_over = _build_boundary_texts(
        "я", max_chunks, _TEST_SAFE_FRAME_BYTES
    )
    for non_exceeding in (text_below, text_exact):
        plan = estimate_ndjson_frame_plan(
            non_exceeding,
            safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
            max_chunks=max_chunks,
            single_frame_encoder=encode_user_ndjson_frame,
        )
        with pytest.raises(ValueError, match="does not exceed"):
            build_capacity_from_plan(plan, config_revision="rev-test")

    over_plan = estimate_ndjson_frame_plan(
        text_over,
        safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
        max_chunks=max_chunks,
        single_frame_encoder=encode_user_ndjson_frame,
    )
    env = build_capacity_from_plan(over_plan, config_revision="rev-test")
    assert isinstance(env, CapacityEnvelope)
    assert env.kind is CapacityKind.WIRE_FRAMES
    assert env.required == max_chunks + 1
    assert env.max_limit == max_chunks
    assert env.safe_frame_bytes == _TEST_SAFE_FRAME_BYTES
    assert env.config_revision == "rev-test"
    assert type(env.delivered_bytes) is int and env.delivered_bytes == 0

    unknown_env = build_capacity_from_plan(
        over_plan, config_revision="rev-test", delivered_bytes=None
    )
    assert unknown_env.delivered_bytes is None
    with pytest.raises(ValueError, match="config_revision"):
        build_capacity_from_plan(over_plan, config_revision="   ")
    with pytest.raises(ValueError, match="delivered_bytes"):
        build_capacity_from_plan(over_plan, config_revision="rev-test", delivered_bytes=-1)


@pytest.mark.parametrize("mode", ["full", "1B", "7B", "random42"])
def test_ndjson_chunk_boundary_invariance(mode: str) -> None:
    prompt = 'Привет, мир! 😀 "quoted"\nline2 ' * 10
    frames = list(iter_ndjson_frames(prompt, safe_frame_bytes=_TEST_SAFE_FRAME_BYTES, max_chunks=16))
    stream = b"".join(frame.ndjson_bytes for frame in frames)
    ref_lines = _reassemble_ndjson_lines(_slice_stream(stream, "full"))
    lines = _reassemble_ndjson_lines(_slice_stream(stream, mode))
    assert lines == ref_lines
    assert len(lines) == len(frames) > 1
    assert "".join(_extract_texts(lines)) == prompt


@pytest.mark.parametrize("mode", ["full", "1B", "7B", "random42"])
def test_framed_ndjson_chunk_boundary_invariance(mode: str) -> None:
    prompt = 'Блок 😀 "json"\nновая строка ' * 10
    frames = list(
        iter_framed_ndjson_frames(
            prompt,
            safe_frame_bytes=256,
            max_chunks=16,
            nonce="boundary42",
            framing_enabled=True,
        )
    )
    stream = b"".join(frame.ndjson_bytes for frame in frames)
    ref_lines = _reassemble_ndjson_lines(_slice_stream(stream, "full"))
    lines = _reassemble_ndjson_lines(_slice_stream(stream, mode))
    assert lines == ref_lines
    assert len(lines) == len(frames) > 1
    assert "".join(unwrap_framed_chunk_text(t) for t in _extract_texts(lines)) == prompt


def test_run_bounded_frame_loop_normal_completes() -> None:
    coordinator = LosslessTransferCoordinator()
    frames = [
        frame.ndjson_bytes
        for frame in iter_ndjson_frames("абвг😀" * 30, safe_frame_bytes=_TEST_SAFE_FRAME_BYTES, max_chunks=16)
    ]
    assert len(frames) >= 2
    in_flight = 0
    written: list[bytes] = []
    acked: list[int] = []

    def write_frame(data: bytes) -> int:
        nonlocal in_flight
        assert len(data) <= _TEST_SAFE_FRAME_BYTES
        in_flight += 1
        assert in_flight <= 1
        assert in_flight * len(data) <= 2 * _TEST_SAFE_FRAME_BYTES
        written.append(data)
        return len(data)

    def await_ack(index: int, _timeout_s: float) -> float:
        nonlocal in_flight
        assert in_flight == 1
        acked.append(index)
        in_flight -= 1
        return 0.001

    snap = coordinator.run_bounded_frame_loop(
        frames, safe_frame_bytes=_TEST_SAFE_FRAME_BYTES, write_frame=write_frame, await_ack=await_ack
    )
    assert snap.phase is TransferPhase.COMPLETED
    assert written == frames and acked == list(range(len(frames)))
    assert in_flight == 0
    empty_snap = coordinator.run_bounded_frame_loop(
        (), safe_frame_bytes=_TEST_SAFE_FRAME_BYTES, write_frame=write_frame, await_ack=await_ack
    )
    assert empty_snap.phase is TransferPhase.COMPLETED
    counters = coordinator.counters_snapshot()
    assert counters.completed_total == 2 and counters.aborted_total == 0


def test_run_bounded_frame_loop_cancel_transitions_to_aborted() -> None:
    coordinator = LosslessTransferCoordinator()
    frame = encode_user_ndjson_frame("payload")
    writes: list[bytes] = []
    acks: list[int] = []
    cancelled_mid = False

    def write_and_cancel(data: bytes) -> int:
        nonlocal cancelled_mid
        writes.append(data)
        cancelled_mid = True
        return len(data)

    pre_snap = coordinator.run_bounded_frame_loop(
        [frame],
        safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
        write_frame=lambda data: writes.append(data) or len(data),
        await_ack=lambda idx, _t: acks.append(idx) or 0.001,
        is_cancelled=lambda: True,
    )
    assert pre_snap.phase is TransferPhase.ABORTED and writes == [] and acks == []

    mid_snap = coordinator.run_bounded_frame_loop(
        [frame],
        safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
        write_frame=write_and_cancel,
        await_ack=lambda idx, _t: acks.append(idx) or 0.001,
        is_cancelled=lambda: cancelled_mid,
    )
    assert mid_snap.phase is TransferPhase.ABORTED and writes == [frame] and acks == []
    assert coordinator.counters_snapshot().aborted_total == 2


def test_run_bounded_frame_loop_timeout_and_oserror_fail_transport() -> None:
    coordinator = LosslessTransferCoordinator()
    frames = [encode_user_ndjson_frame("one"), encode_user_ndjson_frame("two")]
    timeout_writes: list[bytes] = []

    def raise_timeout(_idx: int, _timeout_s: float) -> float:
        raise TimeoutError("ack timed out")

    timeout_snap = coordinator.run_bounded_frame_loop(
        frames,
        safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
        write_frame=lambda data: timeout_writes.append(data) or len(data),
        await_ack=raise_timeout,
    )
    assert timeout_snap.phase is TransferPhase.FAILED_TRANSPORT
    assert timeout_writes == [frames[0]]

    io_acks: list[int] = []

    def raise_oserror(_data: bytes) -> int:
        raise OSError("broken pipe")

    io_snap = coordinator.run_bounded_frame_loop(
        frames,
        safe_frame_bytes=_TEST_SAFE_FRAME_BYTES,
        write_frame=raise_oserror,
        await_ack=lambda idx, _t: io_acks.append(idx) or 0.001,
    )
    assert io_snap.phase is TransferPhase.FAILED_TRANSPORT and io_acks == []
    assert coordinator.counters_snapshot().aborted_total == 2


def test_compute_transport_upper_bound_s() -> None:
    assert compute_transport_upper_bound_s(32) == 8 * 32 + 120


def test_bounded_lossless_transfer_flag_precedence() -> None:
    assert is_bounded_lossless_transfer_enabled({}, None) is False
    assert is_bounded_lossless_transfer_enabled({}, {}) is False
    assert is_bounded_lossless_transfer_enabled({_BOUNDED_FLAG_ENV: "1"}, {}) is True
    assert (
        is_bounded_lossless_transfer_enabled(
            {_BOUNDED_FLAG_ENV: "1"}, {_BOUNDED_FLAG_CFG: False}
        )
        is False
    )
    assert (
        is_bounded_lossless_transfer_enabled(
            {_BOUNDED_FLAG_ENV: "0"}, {_BOUNDED_FLAG_CFG: True}
        )
        is True
    )
