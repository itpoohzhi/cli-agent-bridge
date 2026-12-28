"""Последовательная доставка кадров одного хода AGY на арендованный слот."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_reasoning import PoolReasoningLane
from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from adapters.stdio_drivers.agy_stream_transport import (
    NdjsonLineBuffer, StreamAcc, WorkerTransport, error_result, is_cancelled,
)
from core.agy_resident_chunking import (
    AbortReason, ResidentChunkFsm, ResidentDeliveryPlan, ResidentDeliveryState, plan_resident_delivery,
)
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES, resolve_lossless_limits
from core.lossless_turn_delivery import AckAction, SyntheticAckGate
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.tool_turn_outcome import LiveToolStreamBridge


def maybe_plan_cold_chunking(
    ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy, turn_policy: AgyTurnPolicy,
) -> ResidentDeliveryPlan | None:
    if not turn_policy.resident_chunking_enabled:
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


@dataclass(frozen=True, slots=True)
class ChunkDeliveryOutcome:
    ok: bool
    uncertain_write: bool
    retire_required: bool
    frames_written: int
    acks_received: int
    abort_reason: str = ""


def _outcome(fsm: ResidentChunkFsm) -> ChunkDeliveryOutcome:
    ok = fsm.state is ResidentDeliveryState.COMMITTED
    reason = "stale_epoch" if fsm.abort_reason == AbortReason.EPOCH_MISMATCH else fsm.abort_reason
    return ChunkDeliveryOutcome(
        ok=ok, uncertain_write=fsm.uncertain_write, retire_required=fsm.uncertain_write and not ok,
        frames_written=fsm.frames_written, acks_received=fsm.acks_received, abort_reason=reason,
    )


def _budget(ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm) -> float:
    if not ctx.owns_slot():
        fsm.abort(AbortReason.EPOCH_MISMATCH)
    elif ctx.cancel_fn():
        fsm.abort(AbortReason.CANCELLED)
    else:
        remaining = ctx.deadline_s - ctx.clock()
        if remaining > 0 and ctx.idle_s > 0:
            return min(ctx.idle_s, remaining)
        fsm.abort(AbortReason.DEADLINE_EXCEEDED)
    return 0.0


def _write_frame(
    ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm, frame: bytes, *, is_final: bool,
) -> bool:
    timeout = _budget(ctx, fsm)
    if not timeout:
        return False
    if not fsm.mark_write_started(is_final=is_final):
        fsm.abort(AbortReason.UNEXPECTED_EVENT)
        return False
    # Даже исключение первой записи не доказывает, что stdin остался пустым.
    try:
        ctx.transport.write_frame(frame, timeout_s=timeout, cancel_fn=ctx.cancel_fn)
    except InterruptedError:
        fsm.abort(AbortReason.CANCELLED)
    except Exception:
        fsm.abort(AbortReason.WRITE_ERROR)
    return fsm.state is not ResidentDeliveryState.ABORTED


def _surface_final(ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm, line: str, terminal: bool) -> bool:
    # Обработчик PoolTurnStream возвращает False и на штатном терминале.
    if not ctx.on_final_line(line) and not terminal:
        fsm.abort(AbortReason.FINAL_ERROR)
    return terminal or fsm.state is ResidentDeliveryState.ABORTED


def _line_completed_frame(ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm, line: str) -> bool:
    """Только SURFACE открывает доступ к обработчику пользовательского ответа."""
    chunk = ctx.driver.decode_line(line)
    terminal = ctx.driver.is_terminal(line, chunk)
    if not ctx.owns_slot():
        fsm.abort(AbortReason.EPOCH_MISMATCH)
        return True
    synthetic = fsm.gate.pending_acks > 0
    error = bool(chunk and chunk.error)
    action = fsm.classify_event(
        is_terminal=terminal, has_error=error, epoch=ctx.slot_epoch, cancelled=ctx.cancel_fn(),
        deadline_exceeded=ctx.clock() >= ctx.deadline_s,
        unexpected_tool=synthetic and bool(chunk and chunk.tool_calls),
    )
    if action is AckAction.SUPPRESS_DELTA:
        if error:
            fsm.abort(AbortReason.ACK_ERROR)
        return error
    if action is AckAction.SURFACE:
        return _surface_final(ctx, fsm, line, terminal)
    return True


def _feed_bytes(
    ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm, buf: NdjsonLineBuffer, raw: bytes,
) -> bool:
    if ctx.on_activity is not None:
        ctx.on_activity("chunk")
    lines = buf.feed(raw)
    for index, line in enumerate(lines):
        if line.strip() and _line_completed_frame(ctx, fsm, line):
            # Хвост после ACK получен до следующей записи и не может относиться к ней.
            if fsm.state is ResidentDeliveryState.LEASED:
                if any(map(str.strip, lines[index + 1:])) or buf.flush().strip():
                    fsm.abort(AbortReason.UNEXPECTED_EVENT)
            return True
    return False


def _read_frame(ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm, *, is_final: bool) -> None:
    timeout = _budget(ctx, fsm)
    if not timeout:
        return
    buf = NdjsonLineBuffer()

    def cancelled() -> bool:
        # Скользящее окно транспорта может пережить общий дедлайн хода.
        return not _budget(ctx, fsm)

    for raw in ctx.transport.iter_chunks(timeout, cancel_fn=cancelled):
        if cancelled() or _feed_bytes(ctx, fsm, buf, raw):
            return
    tail = buf.flush()
    if tail.strip() and _line_completed_frame(ctx, fsm, tail):
        return
    fsm.abort(AbortReason.FINAL_ERROR if is_final else AbortReason.ACK_ERROR)


def _deliver_frames(ctx: ChunkDeliveryContext, fsm: ResidentChunkFsm) -> None:
    frames = ctx.plan.frames
    if not frames or ctx.plan.synthetic_count != len(frames) - 1:
        fsm.abort(AbortReason.UNEXPECTED_EVENT)
        return
    for index, frame in enumerate(frames):
        is_final = index == len(frames) - 1
        if not _write_frame(ctx, fsm, frame, is_final=is_final):
            return
        _read_frame(ctx, fsm, is_final=is_final)
        if fsm.state is ResidentDeliveryState.ABORTED:
            return
    if _budget(ctx, fsm) and not fsm.commit(epoch=ctx.slot_epoch):
        fsm.abort(AbortReason.UNEXPECTED_EVENT)


def deliver_chunked_turn(ctx: ChunkDeliveryContext) -> ChunkDeliveryOutcome:
    """Следующий кадр разрешён только после ACK предыдущего, без повторных записей."""
    fsm = ResidentChunkFsm(SyntheticAckGate(ctx.plan.synthetic_count), slot_epoch=ctx.slot_epoch)
    if not fsm.mark_leased(ctx.slot_epoch):
        return ChunkDeliveryOutcome(False, False, False, 0, 0, "stale_epoch")
    try:
        _deliver_frames(ctx, fsm)
    except InterruptedError:
        fsm.abort(AbortReason.CANCELLED)
    except Exception:
        # Не переносим содержимое исключений транспорта или обработчика в отчёт.
        fsm.abort(AbortReason.ACK_ERROR if fsm.gate.pending_acks else AbortReason.FINAL_ERROR)
    return _outcome(fsm)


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
    # Трекер принимает словари, а мост уже вернул типизированные ToolCall.
    canonical = tracker.build_result(final.text, final.reasoning)
    return replace(
        canonical, tool_calls=final.tool_calls, events=final.events, zero_canon_clean_home=False,
    )
