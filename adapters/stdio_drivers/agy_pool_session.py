"""Подготовка кадров и обработка одного хода резидентной сессии AGY."""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from threading import Lock
from typing import SupportsFloat, SupportsIndex

from adapters.agy_live_bridge import build_agy_live_bridge
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver, _INTERNAL_CTX_KEYS
from adapters.stdio_drivers.agy_frame_policy import measure_user_frame
from adapters.stdio_drivers.agy_pool_delivery import ChunkDeliveryContext, ChunkDeliveryOutcome, build_canonical_or_legacy_result, deliver_chunked_turn
from adapters.stdio_drivers.agy_pool_reasoning import PoolReasoningLane
from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from adapters.stdio_drivers.agy_stream_transport import NdjsonLineBuffer, StreamAcc, WorkerTransport, emit_chunk, error_result, is_cancelled, merge_usage
from core.agy_conversation_store import PromptCheckpoint
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta, shape_fingerprint
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_identity import ResidentRequestError
from core.stdio_resident.disconnect_guard import is_client_disconnected_error
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler

@dataclass(frozen=True, slots=True)
class PoolFrame:
    reason: str
    frame: bytes = b""
    delta_len: int = 0
    encoded_frame_bytes: int | None = None

def _normalize_fallback_s(fallback_s: object) -> float:
    if not isinstance(fallback_s, bool) and isinstance(
        fallback_s, (str, bytes, bytearray, memoryview, SupportsFloat, SupportsIndex)
    ):
        try:
            val = float(fallback_s)
        except (TypeError, ValueError, OverflowError):
            val = 0.0
        if math.isfinite(val) and val > 0:
            return val
    from adapters.stdio_drivers.agy_config import load_agy_resident_config
    return float(load_agy_resident_config({}).ttl_s)

def print_timeout_budget_s(ctx: TurnContext, fallback_s: float) -> float:
    fb = _normalize_fallback_s(fallback_s)
    raw, cap = ctx.safety_cap_s, fb
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            fv = float(raw)
        except OverflowError:
            fv = 0.0
        if math.isfinite(fv) and fv > 0:
            cap = fv
    return min(max(1.0, max(cap, fb)), 86400.0)

def extract_spawn_print_timeout_s(argv: Sequence[str], required_s: int) -> int | None:
    if isinstance(required_s, bool) or required_s <= 0:
        return None
    expected, matched, i, n = f"{required_s}s", False, 1, len(argv)
    while i < n:
        token = argv[i]
        if token == "--":
            break
        if token.startswith("--print-timeout="):
            return None
        if token == "--print-timeout":
            if matched or i + 1 >= n or argv[i + 1] != expected:
                return None
            matched, i = True, i + 2
            continue
        i += 1
    return required_s if matched else None

def turn_fingerprint(ctx: TurnContext) -> str:
    tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
    return shape_fingerprint(TurnShape(ctx.target_model or ctx.model, ctx.effort, ctx.cwd, ctx.emulate_tools, tools))

def _encode_measured(prompt: str, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> tuple[bytes, int | None, str]:
    limit = min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES)
    try:
        frame = driver.encode_turn(prompt)
    except ResidentRequestError as exc:
        if exc.http_status != 413:
            return b"", None, "encode_error"
        if type(driver) is not AgyStreamJsonDriver and (match := re.search(r"\((\d+) B\)", str(exc))):
            return b"", int(match[1]), "frame_oversize"
        size = measure_user_frame(prompt, None, _INTERNAL_CTX_KEYS, threshold_bytes=limit).encoded_frame_bytes
        return b"", size, "frame_oversize"
    except (TypeError, ValueError):
        return b"", None, "encode_error"
    size = len(frame)
    return (frame, size, "ok") if size <= limit else (b"", size, "frame_oversize")

def cold_frame(ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> PoolFrame:
    frame, size, reason = _encode_measured(ctx.prompt, driver, policy)
    return PoolFrame(reason, frame, 0, size)

def warm_frame(
    ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy,
    fingerprint: str, previous_fp: str, checkpoint: PromptCheckpoint | None,
) -> PoolFrame:
    if fingerprint != previous_fp:
        return PoolFrame("shape_changed")
    if checkpoint is None:
        return PoolFrame("missing_checkpoint")
    decision = select_delta(ctx.prompt, fingerprint, checkpoint)
    if decision.reason != "resumed" or not decision.delta.strip():
        return PoolFrame(decision.reason if decision.reason != "resumed" else "empty_delta")
    frame, size, reason = _encode_measured(decision.delta, driver, policy)
    return PoolFrame("resumed" if reason == "ok" else f"delta_{reason}", frame, len(decision.delta), size)

def checkpoint_for(ctx: TurnContext, fingerprint: str, result: TurnResult) -> PromptCheckpoint | None:
    echo = build_echo(result.text, tool_calls=result.tool_calls)
    checkpoint = make_checkpoint(ctx.prompt, fingerprint, echo)
    return checkpoint if checkpoint.echo and checkpoint.digest else None

class PoolTurnStream:
    """Один ход с общей проверкой владения для дельт и финального flush."""

    def __init__(
        self, ctx: TurnContext, writer: StreamSink | None, emit_lock: Lock, owns_slot: Callable[[], bool],
        *, reasoning_lane: PoolReasoningLane | None = None, turn_policy: AgyTurnPolicy | None = None,
    ) -> None:
        self._ctx, self._writer, self._emit_lock, self._owns_slot = ctx, writer, emit_lock, owns_slot
        self._reasoning_lane, self._turn_policy = reasoning_lane, turn_policy
        self._usage_tracker = PoolTurnUsageTracker() if turn_policy is not None and turn_policy.pool_canonical_usage_enabled else None
        self._content_barrier, self._finished = False, False
        self._final_result: TurnResult | None = None
        self._close_lock = Lock()
        self._acc = StreamAcc()
        self._reconciler = TerminalTextReconciler(enabled=True)
        self._bridge = build_agy_live_bridge(
            emulate_tools=True, sse_writer=self._emit_normalized, tool_schemas=ctx.tool_schemas,
            tool_choice=getattr(ctx, "tool_choice", None), turn_policy=turn_policy,
            req_id=getattr(ctx, "rid", "") or getattr(ctx, "req_id", ""),
        ) if ctx.emulate_tools else None

    def attach_reasoning_lane(self, lane: PoolReasoningLane | None) -> None:
        self._reasoning_lane = lane

    @property
    def reasoning_retire_required(self) -> bool:
        return self._reasoning_lane is not None and self._reasoning_lane.retire_required

    def emit_sqlite_reasoning(self, text: str) -> bool:
        with self._emit_lock:
            if self._content_barrier or self._acc.err or self._cancelled():
                return False
            if not self._owns_slot():
                self._acc.err = "aborted_or_evicted"
                return False
            if self._bridge is not None:
                return self._emit_bridge(text)
            return self._emit_normalized("reasoning", text)

    def _close_reasoning_before_content(self) -> None:
        with self._close_lock:
            if self._content_barrier:
                return
            lane = self._reasoning_lane
            if lane is not None:
                # Финальный drain может вызвать emit_sqlite_reasoning из reader thread.
                lane.drain_and_close(allow_final_drain=not self._cancelled())
            with self._emit_lock:
                self._content_barrier = True

    def _forward(self, kind: str, text: str) -> bool:
        if not self._owns_slot():
            self._acc.err = "aborted_or_evicted"
            return False
        if self._writer is not None and not self._writer(kind, text):
            self._acc.err = "client_disconnected"
            return False
        return True

    def _emit_normalized(self, kind: str, text: str) -> bool:
        parts = self._acc.texts if kind == "content" else self._acc.reasonings
        parts.append(text)
        return self._forward(kind, text)

    def _consume_chunk(self, chunk: DecodedChunk) -> bool:
        acc = self._acc
        if self._usage_tracker is not None:
            self._usage_tracker.observe(chunk.usage, is_synthetic=False)
        acc.usage, acc.err = merge_usage(chunk, acc.usage), chunk.error or acc.err
        chunk = self._reconciler.apply(chunk)
        if self._bridge is None:
            return emit_chunk(self._forward if self._writer is not None else None, chunk, acc)
        self._bridge.on_delta_tool_calls(chunk.tool_calls)
        return self._emit_bridge(chunk.reasoning, chunk.text)

    def _emit_bridge(self, reasoning: str, content: str | None = None) -> bool:
        assert self._bridge is not None
        try:
            if not self._bridge.on_sse_event("reasoning", reasoning):
                return False
            return content is None or self._bridge.on_sse_event("content", content)
        except ResidentStreamError as exc:
            if not self._acc.err or not is_client_disconnected_error(exc):
                raise
            return False

    def _consume_line(self, driver: AgyStreamJsonDriver, line: str) -> bool:
        if not line.strip():
            return True
        chunk = driver.decode_line(line)
        lane = self._reasoning_lane
        if chunk is not None and (chunk.text or chunk.tool_calls):
            self._close_reasoning_before_content()
        with self._emit_lock:
            if not self._owns_slot():
                self._acc.err = "aborted_or_evicted"
                return False
            if self._acc.err:
                return False
            if lane is not None:
                lane.observe_control_line(line, chunk.raw if chunk is not None else None)
            if chunk is not None:
                effective = chunk
                if lane is not None and lane.active and chunk.reasoning:
                    effective = replace(chunk, reasoning="")
                if not self._consume_chunk(effective):
                    return False
            self._acc.done = driver.is_terminal(line, chunk)
            return not self._acc.done

    def _cancelled(self) -> bool:
        return is_cancelled(self._ctx)

    def read_chunked(self, ctx: ChunkDeliveryContext) -> ChunkDeliveryOutcome:
        def consume(line: str) -> bool:
            more = ctx.on_final_line(line)
            if self._acc.err:  # Отказ записи клиенту возможен и на терминальной строке.
                raise ResidentStreamError(code="final_error")
            return more

        return deliver_chunked_turn(replace(ctx, on_final_line=consume))

    def read(
        self, driver: AgyStreamJsonDriver, transport: WorkerTransport, frame: bytes, idle_s: float,
        *, pre_write_check: Callable[[], bool] | None = None,
    ) -> None:
        buf, ctx = NdjsonLineBuffer(), self._ctx
        if not self._owns_slot():
            self._acc.err = "aborted_or_evicted"
            return
        if ctx.register_pgid is not None:
            ctx.register_pgid(transport.pgid)
        lane = self._reasoning_lane
        if (
            (pre_write_check is not None and not pre_write_check())
            or (lane is not None and not lane.verify_pre_write())
        ):
            self._acc.err = "late_commit_detected"
            return
        transport.write_frame(frame, timeout_s=idle_s, cancel_fn=self._cancelled)
        for raw in transport.iter_chunks(idle_s, cancel_fn=self._cancelled):
            if self._cancelled():
                self._acc.err = "cancelled"
                return
            if not all(self._consume_line(driver, line) for line in buf.feed(raw)):
                return
            if ctx.on_activity is not None:
                ctx.on_activity("chunk")
        if tail := buf.flush():
            _ = self._consume_line(driver, tail)

    def fail(self, reason: str) -> TurnResult:
        return error_result(self._acc, reason)

    def finish(self) -> TurnResult:
        if self._finished and self._final_result is not None:
            return self._final_result
        self._close_reasoning_before_content()
        lane = self._reasoning_lane
        late_commit = lane is not None and lane.late_commit_detected
        with self._emit_lock:
            if self._finished and self._final_result is not None:
                return self._final_result
            result = self.fail("late_commit_detected") if late_commit else self._finish_locked()
            self._final_result, self._finished = result, True
            return result

    def _finish_locked(self) -> TurnResult:
        acc = self._acc
        if acc.err or not acc.done:
            return self.fail("aborted_or_incomplete")
        if not self._owns_slot():
            return self.fail("aborted_or_evicted")
        if self._cancelled():
            return self.fail("cancelled")
        return build_canonical_or_legacy_result(
            self._usage_tracker, acc, self._bridge, is_client_gone_err=is_client_disconnected_error,
        )
