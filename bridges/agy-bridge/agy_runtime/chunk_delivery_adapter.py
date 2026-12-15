"""Sequential stream-json chunk delivery adapter with Phase A ACK draining."""

from __future__ import annotations

import os
import queue
import subprocess
import time
from dataclasses import dataclass, replace
from typing import Any

from core.stdio_resident.child_diagnostics import BoundedStderrCollector, parse_child_diagnostics_config
from core.lossless_ack_policy import ack_sliding_enabled
from core.lossless_chunk_framing import (
    framing_nonce_for_text,
    is_chunk_framing_enabled,
    iter_framed_ndjson_frames,
)
from core.lossless_chunker import ChunkLimitExceededError
from core.lossless_contracts import LosslessLimits, LossReceipt, build_loss_receipt
from core.lossless_delivery_policy import (
    CancelFlag as CancelFlag,
    ChunkDeliveryOptions,
    format_lossless_event,
    parse_ack_event as parse_ack_event,
)
from core.lossless_fsm import (
    EffectKind,
    EventKind,
    SessionEvent,
    SessionSnapshot,
    SessionState,
    step,
)

from .chunk_ack_reader import (
    FrameWaitSpec,
    _AckReader as _AckReader,
    _is_cancelled,
    ack_outcome,
    cancel_ev as _cancel_ev,
    close_stdin,
    io_err as _io_err,
    open_ack_reader,
    phase_a_deadline,
    reader_telemetry,
    wait_synthetic_ack,
    write_ndjson_frame,
)
from .process_admission_guard import ProcessAdmissionGuard

_parse_ack_event = parse_ack_event
_FRAMING_ENV = "AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED"
_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ChunkDeliveryResult:
    """Outcome of a lossless chunked delivery turn."""

    ok: bool
    state: SessionState
    chunks_delivered: int
    anchor_committed: bool
    stdout_lines: tuple[str, ...]
    final_turn_lines: tuple[str, ...] = ()
    http_status: int = 200
    receipt: LossReceipt | None = None
    reason: str = ""
    had_progress: bool = False
    idle_window_s: float | None = None
    sliding_resets: int = 0
    stderr_tail: str = ""


@dataclass(frozen=True)
class _DeliveryContext:
    raw_bytes: bytes
    limits: LosslessLimits
    guard: ProcessAdmissionGuard
    proc: subprocess.Popen[bytes]
    collected: list[str]
    options: ChunkDeliveryOptions
    reader: _AckReader | None
    nonce: str | None = None
    phase_deadline: float = 0.0
    sliding_enabled: bool = True


def _fsm_step(
    snap: SessionSnapshot, event: SessionEvent, options: ChunkDeliveryOptions
) -> tuple[SessionSnapshot, tuple[Any, ...]]:
    nxt, effects = step(snap, event)
    cb = options.hooks.on_snapshot if options.hooks else None
    if cb:
        cb(nxt)
    return nxt, tuple(effects)


def _log(opts: ChunkDeliveryOptions, name: str, **fields: object) -> None:
    opts.log_fn(format_lossless_event(name, {"req_id": opts.request_id, **fields}))


def _result(
    ctx: _DeliveryContext, snap: SessionSnapshot, **kw: Any
) -> ChunkDeliveryResult:
    progress, resets = reader_telemetry(ctx.reader)
    return ChunkDeliveryResult(
        state=snap.state,
        chunks_delivered=snap.acked_chunks,
        anchor_committed=False,
        stdout_lines=tuple(ctx.collected),
        had_progress=progress,
        idle_window_s=ctx.options.chunk_ack_timeout_s,
        sliding_resets=resets,
        **kw,
    )


def _apply_failure_effects(
    ctx: _DeliveryContext, effects: tuple[Any, ...], reason: str
) -> int:
    http_status, torndown = 400, False
    for eff in effects:
        if eff.kind is EffectKind.TEARDOWN_PGID:
            ctx.guard.teardown_process(ctx.proc)
            torndown = True
        elif eff.kind is EffectKind.EMIT_LOSS_RECEIPT and eff.http_status:
            http_status = eff.http_status
    if reason == "ack_reader_stuck" and not torndown:
        ctx.guard.teardown_process(ctx.proc)
        torndown = True
    if torndown:
        _log(ctx.options, "teardown", reason=reason)
    return http_status


def _stdin_failure_stderr(ctx: _DeliveryContext, reason: str) -> str:
    """Capture available stderr without waiting on a live child or leaking secrets."""
    if reason != "stdin_write_failed" or ctx.proc.stderr is None:
        return ""
    cfg = parse_child_diagnostics_config(os.environ)
    collector = BoundedStderrCollector(cfg.max_stderr_bytes, max_lines=cfg.max_stderr_lines)
    try:
        _ = collector.drain_nonblocking(ctx.proc.stderr.fileno())
    except (OSError, ValueError):
        return ""
    return collector.snapshot_redacted((ctx.raw_bytes.decode("utf-8", "replace"),)).strip()


def _finalize_failure(
    ctx: _DeliveryContext, snap: SessionSnapshot, event: SessionEvent
) -> ChunkDeliveryResult:
    """Step FSM on failure event, apply teardown effects, and build receipt."""
    snap, effects = _fsm_step(snap, event, ctx.options)
    reason = event.reason
    stderr_tail = _stdin_failure_stderr(ctx, reason)
    http_status = _apply_failure_effects(ctx, effects, reason)
    salt = ctx.options.hooks.salt if ctx.options.hooks else None
    receipt = build_loss_receipt(
        reason=reason,
        http_status=http_status,
        prompt_raw=ctx.raw_bytes,
        delivered_bytes=0,
        chunk_count=snap.acked_chunks,
        chunk_index=event.seq,
        digest_mode=ctx.limits.digest_mode,
        salt=salt,
    )
    return _result(
        ctx, snap, ok=False, http_status=http_status, receipt=receipt, reason=reason,
        stderr_tail=stderr_tail,
    )


def _write_frame(
    ctx: _DeliveryContext, snap: SessionSnapshot, frame: object
) -> tuple[SessionSnapshot, ChunkDeliveryResult | None]:
    """Emit SEND_CHUNK and write one NDJSON frame to proc.stdin."""
    idx, f_epoch = int(getattr(frame, "index")), int(getattr(frame, "epoch"))
    is_syn = bool(getattr(frame, "is_synthetic"))
    ndjson: bytes = getattr(frame, "ndjson_bytes")
    ep = ctx.options.epoch
    cancel = ctx.options.hooks.cancel_event if ctx.options.hooks else None
    err: ChunkDeliveryResult | None = None
    if _is_cancelled(cancel):
        err = _finalize_failure(ctx, snap, _cancel_ev(ep, idx))
    else:
        send_ev = SessionEvent(
            EventKind.SEND_CHUNK, epoch=f_epoch, seq=idx, is_synthetic=is_syn
        )
        snap, _ = _fsm_step(snap, send_ev, ctx.options)
        reason = (
            "stdin_unavailable"
            if snap.is_terminal
            else write_ndjson_frame(ctx.proc.stdin, ndjson)
        )
        if reason:
            err = _finalize_failure(ctx, snap, _io_err(ep, idx, reason))
    return snap, err


def _deliver_synthetic(
    ctx: _DeliveryContext, snap: SessionSnapshot, frame: object
) -> tuple[SessionSnapshot, ChunkDeliveryResult | None]:
    """Write a synthetic frame and wait for its Phase A ACK."""
    snap, err = _write_frame(ctx, snap, frame)
    if not err and ctx.reader:
        idx, ep = int(getattr(frame, "index")), ctx.options.epoch
        status, ack_epoch = wait_synthetic_ack(
            ctx.reader,
            ctx.collected,
            ctx.options,
            FrameWaitSpec(idx, ctx.nonce, ctx.phase_deadline, ctx.sliding_enabled),
        )
        event, log_ev = ack_outcome(status, ack_epoch, epoch=ep, idx=idx)
        if event.kind is EventKind.ACK_OK:
            snap, _ = _fsm_step(snap, event, ctx.options)
        else:
            if log_ev:
                _log(ctx.options, log_ev, seq=idx)
            err = _finalize_failure(ctx, snap, event)
    return snap, err


def _execute_delivery(
    ctx: _DeliveryContext, snap: SessionSnapshot, frames: list[object]
) -> ChunkDeliveryResult:
    """Drain K = N - 1 synthetic ACKs via _AckReader, then send final frame N."""
    opts, k = ctx.options, len(frames) - 1
    _log(opts, "delivery_start", chunks=len(frames), epoch=opts.epoch)
    reader = open_ack_reader(
        ctx.proc.stdout, k, clock_fn=time.monotonic, queue_factory=queue.Queue
    )
    deadline = phase_a_deadline(
        time.monotonic, len(frames), opts, ctx.limits.kill_grace_s
    )
    sliding_on = ack_sliding_enabled(os.environ, getattr(opts, "dynamic_cfg", None))
    run_ctx = replace(
        ctx, reader=reader, phase_deadline=deadline, sliding_enabled=sliding_on
    )
    err: ChunkDeliveryResult | None = None
    for frame in frames[:-1]:
        snap, err = _deliver_synthetic(run_ctx, snap, frame)
        if err:
            break
    if not err and reader and not reader.join(opts.chunk_ack_timeout_s):
        idx = int(getattr(frames[-1], "index"))
        stuck = _io_err(opts.epoch, idx, "ack_reader_stuck")
        err = _finalize_failure(run_ctx, snap, stuck)
    if not err:
        if opts.hooks and opts.hooks.on_phase_a_complete:
            opts.hooks.on_phase_a_complete()
        snap, err = _write_frame(run_ctx, snap, frames[-1])
    res = err if err else _result(run_ctx, snap, ok=True)
    return res


def _default_options(limits: LosslessLimits) -> ChunkDeliveryOptions:
    return ChunkDeliveryOptions(
        chunk_ack_timeout_s=limits.chunk_ack_timeout_s,
        request_id="unknown",
        log_fn=lambda _m: None,
    )


def deliver_chunked_prompt(
    proc: subprocess.Popen[bytes],
    prompt_text: str,
    limits: LosslessLimits,
    guard: ProcessAdmissionGuard,
    *,
    options: ChunkDeliveryOptions | None = None,
    tool_emulation: bool = False,
) -> ChunkDeliveryResult:
    """Deliver prompt_text as NDJSON frames; Phase A drains K = N - 1 ACKs."""
    opts = options if options else _default_options(limits)
    raw_bytes = prompt_text.encode("utf-8")
    snap = SessionSnapshot(
        state=SessionState.INIT, active_epoch=opts.epoch, max_chunks=limits.max_chunks
    )
    framing_on = is_chunk_framing_enabled()
    nonce = framing_nonce_for_text(prompt_text)
    cn = nonce if framing_on else None
    ctx = _DeliveryContext(raw_bytes, limits, guard, proc, [], opts, None, cn)
    try:
        frames = list(
            iter_framed_ndjson_frames(
                prompt_text,
                safe_frame_bytes=limits.safe_frame_bytes,
                max_chunks=limits.max_chunks,
                epoch=opts.epoch,
                nonce=nonce,
                framing_enabled=framing_on,
                tool_emulation=tool_emulation,
            )
        )
        return _execute_delivery(ctx, snap, frames)
    except ChunkLimitExceededError:
        reason = "chunk_limit_exceeded"
        seq = snap.expected_seq
        ev = SessionEvent(EventKind.OVERFLOW, epoch=opts.epoch, seq=seq, reason=reason)
        return _finalize_failure(ctx, snap, ev)
    finally:
        close_stdin(proc)
