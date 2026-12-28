"""Последовательная доставка кадров одного хода AGY на арендованный слот."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Protocol

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_reasoning import PoolReasoningLane
from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from adapters.stdio_drivers.agy_stream_transport import (
    NdjsonLineBuffer, StreamAcc, WorkerTransport, error_result, is_cancelled,
)
from core.agy_resident_chunking import (
    AbortReason, ChunkDeliveryOutcome as ChunkDeliveryOutcome, ChunkEventInput, ResidentChunkState,
    ResidentDeliveryPlan, ResidentDeliveryState,
    abort_delivery, classify_chunk_event, commit_delivery, lease_delivery, plan_resident_delivery, start_frame_write,
)
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, resolve_lossless_limits
from core.lossless_turn_delivery import AckAction, SyntheticAckGate
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge

def _driver_ack_pair(driver: object) -> tuple[Callable[[object, str], str], Callable[[int, bytes], str]] | None:
    if not getattr(driver, "supports_correlated_chunk_ack", False):
        return None
    extract: Callable[[object, str], str] | None = getattr(driver, "extract_chunk_ack_token", None)
    expected: Callable[[int, bytes], str] | None = getattr(driver, "expected_chunk_ack_token", None)
    return (extract, expected) if callable(extract) and callable(expected) else None

def maybe_plan_cold_chunking(
    ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy, turn_policy: AgyTurnPolicy,
) -> ResidentDeliveryPlan | None:
    if not turn_policy.resident_chunking_enabled or _driver_ack_pair(driver) is None:
        return None
    return plan_resident_delivery(
        ctx.prompt, driver.encode_turn, limits=resolve_lossless_limits(os.environ),
        threshold_bytes=min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES), tool_emulation=ctx.emulate_tools,
    )

@dataclass(frozen=True, slots=True)
class ChunkDeliveryContext:
    driver: AgyStreamJsonDriver
    transport: WorkerTransport
    plan: ResidentDeliveryPlan
    slot_epoch: int
    owns_slot: Callable[[], bool]
    cancel_fn: Callable[[], bool]
    idle_s: float
    deadline_s: float
    clock: Callable[[], float]
    on_final_line: Callable[[str], bool]
    on_activity: Callable[[str], None] | None = None
    max_frame_bytes: int = HARD_FRAME_CLAMP_BYTES
    require_ack_correlation: bool = True
    ack_token_fn: Callable[[object, str], str] | None = None
    expected_ack_token_fn: Callable[[int, bytes], str] | None = None

def _budget(ctx: ChunkDeliveryContext, state: ResidentChunkState) -> tuple[ResidentChunkState, float]:
    if not ctx.owns_slot():
        return abort_delivery(state, AbortReason.EPOCH_MISMATCH), 0.0
    if ctx.cancel_fn():
        return abort_delivery(state, AbortReason.CANCELLED), 0.0
    remaining = ctx.deadline_s - ctx.clock()
    if remaining > 0 and ctx.idle_s > 0:
        return state, min(ctx.idle_s, remaining)
    return abort_delivery(state, AbortReason.DEADLINE_EXCEEDED), 0.0

def _write_frame(
    ctx: ChunkDeliveryContext, state: ResidentChunkState, frame: bytes, *, is_final: bool, expected_ack_token: str = "",
) -> ResidentChunkState:
    if not is_final and ctx.require_ack_correlation and not expected_ack_token:
        return abort_delivery(state, AbortReason.ACK_ERROR)
    state, timeout = _budget(ctx, state)
    if not timeout:
        return state
    if not ctx.owns_slot():
        return abort_delivery(state, AbortReason.EPOCH_MISMATCH)
    state, started = start_frame_write(state, is_final=is_final, expected_ack_token=expected_ack_token)
    if not started:
        return abort_delivery(state, AbortReason.UNEXPECTED_EVENT)
    try:
        ctx.transport.write_frame(frame, timeout_s=timeout, cancel_fn=lambda: ctx.cancel_fn() or not ctx.owns_slot())
    except Exception as exc:
        logging.getLogger(__name__).debug("agy_chunk_delivery_err exc=%s", type(exc).__name__)
        reason = AbortReason.CANCELLED if isinstance(exc, InterruptedError) else AbortReason.WRITE_ERROR
        return abort_delivery(state, reason if ctx.owns_slot() else AbortReason.EPOCH_MISMATCH)
    return state

def _line_completed_frame(ctx: ChunkDeliveryContext, state: ResidentChunkState, line: str) -> ResidentChunkState:
    chunk = ctx.driver.decode_line(line)
    terminal = ctx.driver.is_terminal(line, chunk)
    if not ctx.owns_slot():
        return abort_delivery(state, AbortReason.EPOCH_MISMATCH)
    synthetic = state.gate.pending_acks > 0
    token = ""
    if synthetic and ctx.ack_token_fn is not None:
        token = ctx.ack_token_fn(chunk, line)
    elif synthetic and not ctx.require_ack_correlation:
        token = hashlib.sha256(line.encode("utf-8")).hexdigest()
    error = bool(chunk and chunk.error)
    state, action = classify_chunk_event(state, ChunkEventInput(
        is_terminal=terminal, has_error=error, epoch=ctx.slot_epoch, cancelled=ctx.cancel_fn(),
        deadline_exceeded=ctx.clock() >= ctx.deadline_s,
        unexpected_tool=synthetic and bool(chunk and chunk.tool_calls),
        ack_token=token, require_ack_correlation=ctx.require_ack_correlation,
    ))
    if action is AckAction.SUPPRESS_DELTA and error:
        return abort_delivery(state, AbortReason.ACK_ERROR)
    if action is AckAction.SURFACE and not ctx.on_final_line(line) and not terminal:
        return abort_delivery(state, AbortReason.FINAL_ERROR)
    return state

_FRAME_TERMINALS = (ResidentDeliveryState.LEASED, ResidentDeliveryState.FINAL_TERMINAL)

def _feed_bytes(ctx: ChunkDeliveryContext, state: ResidentChunkState, buf: NdjsonLineBuffer, raw: bytes) -> ResidentChunkState:
    if ctx.on_activity is not None:
        ctx.on_activity("chunk")
    for index, line in enumerate(lines := buf.feed(raw)):
        if not line.strip():
            continue
        state = _line_completed_frame(ctx, state, line)
        if state.state is ResidentDeliveryState.ABORTED:
            break
        if state.state in _FRAME_TERMINALS:
            if any(map(str.strip, lines[index + 1:])) or buf.flush().strip():
                return abort_delivery(state, AbortReason.UNEXPECTED_EVENT)
            break
    return state

def _read_frame(ctx: ChunkDeliveryContext, state: ResidentChunkState, *, is_final: bool) -> ResidentChunkState:
    state, timeout = _budget(ctx, state)
    if not timeout:
        return state
    buf = NdjsonLineBuffer()

    def cancelled() -> bool:
        nonlocal state
        state, remaining = _budget(ctx, state)
        return not remaining

    try:
        for raw in ctx.transport.iter_chunks(timeout, cancel_fn=cancelled):
            if cancelled():
                return state
            state = _feed_bytes(ctx, state, buf, raw)
            if state.state is ResidentDeliveryState.ABORTED or state.state in _FRAME_TERMINALS:
                return state
    except InterruptedError:
        return abort_delivery(state, AbortReason.CANCELLED)
    if not cancelled() and (tail := buf.flush()).strip():
        state = _line_completed_frame(ctx, state, tail)
    reason = AbortReason.FINAL_ERROR if is_final else AbortReason.ACK_ERROR
    return state if state.state in _FRAME_TERMINALS else abort_delivery(state, reason)

def _deliver_frames(ctx: ChunkDeliveryContext, state: ResidentChunkState) -> Iterator[ResidentChunkState]:
    frames, cap = ctx.plan.frames, ctx.plan.frame_cap(ctx.max_frame_bytes)
    if cap <= 0 or not frames or ctx.plan.synthetic_count != len(frames) - 1 or not all(0 < len(f) <= cap for f in frames):
        yield abort_delivery(state, AbortReason.UNEXPECTED_EVENT)
        return
    for index, frame in enumerate(frames):
        is_final = index == len(frames) - 1
        expected = ctx.expected_ack_token_fn(index, frame) if not is_final and ctx.expected_ack_token_fn is not None else ""
        if not is_final and ctx.require_ack_correlation and not expected:
            yield abort_delivery(state, AbortReason.ACK_ERROR)
            return
        state = _write_frame(ctx, state, frame, is_final=is_final, expected_ack_token=expected)
        yield state
        if state.state is ResidentDeliveryState.ABORTED:
            return
        state = _read_frame(ctx, state, is_final=is_final)
        yield state
        if state.state is ResidentDeliveryState.ABORTED:
            return
    state, _ = _budget(ctx, state)
    state, committed = commit_delivery(state, epoch=ctx.slot_epoch)
    yield state if committed else abort_delivery(state, AbortReason.UNEXPECTED_EVENT)

def deliver_chunked_turn(ctx: ChunkDeliveryContext) -> ChunkDeliveryOutcome:
    state = ResidentChunkState(SyntheticAckGate(ctx.plan.synthetic_count), slot_epoch=ctx.slot_epoch)
    state, leased = lease_delivery(state, ctx.slot_epoch)
    if not leased:
        return ChunkDeliveryOutcome.from_state(abort_delivery(state, AbortReason.EPOCH_MISMATCH))
    try:
        # Сохраняем состояние перед следующим обращением к транспорту.
        for state in _deliver_frames(ctx, state):
            pass
    except InterruptedError:
        state = abort_delivery(state, AbortReason.CANCELLED)
    except Exception as exc:
        logging.getLogger(__name__).debug("agy_chunk_delivery_err exc=%s", type(exc).__name__)
        state = abort_delivery(state, AbortReason.ACK_ERROR if state.gate.pending_acks else AbortReason.FINAL_ERROR)
    return ChunkDeliveryOutcome.from_state(state)

@dataclass(frozen=True, slots=True)
class PoolReadContext:
    ctx: TurnContext
    transport: WorkerTransport
    epoch: int
    owns_slot: Callable[[], bool]
    clock: Callable[[], float]
    default_idle_s: float
    pre_write_check: Callable[[], bool] | None
    print_budget_s: Callable[[TurnContext, float], float]
    max_frame_bytes: int = HARD_FRAME_CLAMP_BYTES

class _PoolTurnReader(Protocol):
    def read(self, driver: AgyStreamJsonDriver, transport: WorkerTransport, frame: bytes, idle_s: float,
             *, pre_write_check: Callable[[], bool] | None = None) -> None: ...
    def read_chunked(self, ctx: ChunkDeliveryContext) -> ChunkDeliveryOutcome: ...
    def _consume_line(self, driver: AgyStreamJsonDriver, line: str) -> bool: ...
    def finish(self) -> TurnResult: ...
    def fail(self, reason: str) -> TurnResult: ...

def read_pool_turn(
    stream: _PoolTurnReader, driver: AgyStreamJsonDriver, payload: bytes | ResidentDeliveryPlan,
    read: PoolReadContext, lane: PoolReasoningLane | None,
) -> tuple[TurnResult, bool]:
    clean_ok = False
    try:
        ctx = read.ctx
        idle_s = max(0.05, float(ctx.idle_timeout_s or read.default_idle_s))
        if isinstance(payload, bytes):
            stream.read(driver, read.transport, payload, idle_s, pre_write_check=read.pre_write_check)
        else:
            pair = _driver_ack_pair(driver) if payload.synthetic_count > 0 else (None, None)
            if pair is None:
                return stream.fail("ack_correlation_unavailable"), False
            if not read.owns_slot():
                return stream.fail("aborted_or_evicted"), False
            if ctx.register_pgid is not None:
                ctx.register_pgid(read.transport.pgid)
            if (read.pre_write_check is not None and not read.pre_write_check()) or (
                lane is not None and not lane.verify_pre_write()
            ):
                return stream.fail("late_commit_detected"), False
            outcome = stream.read_chunked(ChunkDeliveryContext(
                driver, read.transport, payload, read.epoch, owns_slot=read.owns_slot,
                cancel_fn=lambda: is_cancelled(ctx), idle_s=idle_s, clock=read.clock,
                deadline_s=read.clock() + read.print_budget_s(ctx, driver.config.ttl_s),
                on_final_line=lambda line: stream._consume_line(driver, line), on_activity=ctx.on_activity,
                ack_token_fn=pair[0], expected_ack_token_fn=pair[1], max_frame_bytes=payload.frame_cap(read.max_frame_bytes),
            ))
            if outcome.retire_required or not outcome.ok:
                return stream.fail(outcome.abort_reason or "chunk_delivery_failed"), False
        result = stream.finish()
        clean_ok = result.state == "done" and result.rc == 0 and not result.err
        return result, clean_ok
    finally:
        if lane is not None:
            lane.drain_and_close(allow_final_drain=clean_ok)
            lane.record_turn_outcome(clean_terminal=clean_ok)

def build_canonical_or_legacy_result(
    tracker: PoolTurnUsageTracker | None, acc: StreamAcc, bridge: LiveToolStreamBridge | None,
    *, is_client_gone_err: Callable[[BaseException], bool],
) -> TurnResult:
    """Финализируем мост ровно один раз, сохраняя события и типы вызовов."""
    if bridge is None:
        final = TurnResult(text="".join(acc.texts), reasoning="".join(acc.reasonings))
    else:
        try:
            final = bridge.finalize()
        except ResidentStreamError as exc:
            if not acc.err or not is_client_gone_err(exc):
                raise
            return error_result(acc, acc.err)
        if acc.err:
            return error_result(acc, acc.err)
    if tracker is None:
        return replace(final, usage=acc.usage, zero_canon_clean_home=False)
    canonical = tracker.build_result(final.text, final.reasoning)
    return replace(canonical, tool_calls=final.tool_calls, events=final.events, zero_canon_clean_home=False)
