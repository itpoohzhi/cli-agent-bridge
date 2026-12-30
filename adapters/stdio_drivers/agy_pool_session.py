"""Подготовка кадров и обработка одного хода резидентной сессии AGY."""
from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from threading import Lock
from typing import SupportsFloat, SupportsIndex

from adapters.agy_live_bridge import build_agy_live_bridge
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver, _INTERNAL_CTX_KEYS
from adapters.stdio_drivers.agy_pool_delivery import ChunkDeliveryContext, ChunkDeliveryOutcome, build_canonical_or_legacy_result, deliver_chunked_turn
from adapters.stdio_drivers.agy_pool_reasoning import PoolReasoningLane
from adapters.stdio_drivers.agy_pool_usage import PoolTurnUsageTracker
from adapters.stdio_drivers.agy_resident_turn_io import encode_measured_frame, read_resident_turn_stream
from adapters.stdio_drivers.agy_stream_transport import StreamAcc, WorkerTransport, emit_chunk, error_result, is_cancelled, merge_usage
from core.agy_conversation_store import PromptCheckpoint
from core.agy_native_early_stop import NATIVE_TOOL_EARLY_STOP_ERR, ctx_has_attachments, ctx_is_zero_canon, load_native_tool_early_stop_enabled, should_early_stop_native_tool
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta, shape_fingerprint
from core.agy_resident_home import PoolPolicy
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.stdio_resident.disconnect_guard import is_client_disconnected_error
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.resident_turn_metrics import ResidentTurnTimer, format_timing_log_line
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler

_LOG = logging.getLogger(__name__)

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

def _encode_measured(prompt: str, driver: AgyStreamJsonDriver, policy: PoolPolicy, *, admission_enabled: bool = False) -> tuple[bytes, int | None, str]:
    return encode_measured_frame(prompt, driver, policy, _INTERNAL_CTX_KEYS, admission_enabled=admission_enabled)

def cold_frame(ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy, *, admission_enabled: bool = False) -> PoolFrame:
    frame, size, reason = _encode_measured(ctx.prompt, driver, policy, admission_enabled=admission_enabled)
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
        *, reasoning_lane: PoolReasoningLane | None = None, turn_policy: AgyTurnPolicy | None = None, standby_hit: bool = False,
    ) -> None:
        self._ctx, self._writer, self._emit_lock, self._owns_slot = ctx, writer, emit_lock, owns_slot
        self._native_tool_early_stop = load_native_tool_early_stop_enabled()
        self._reasoning_lane, self._turn_policy = reasoning_lane, turn_policy
        self._usage_tracker = PoolTurnUsageTracker() if turn_policy is not None and turn_policy.pool_canonical_usage_enabled else None
        self._timer = ResidentTurnTimer() if (turn_policy is not None and turn_policy.accel.timing_enabled) else None
        if self._timer is not None:
            self._timer.set_flags(standby_hit=standby_hit)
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
            if self._native_tool_early_stop and chunk is not None and chunk.tool_calls and should_early_stop_native_tool(
                emulate_tools=bool(self._ctx.emulate_tools), has_attachments=ctx_has_attachments(self._ctx),
                zero_canon=ctx_is_zero_canon(self._ctx), tool_calls=chunk.tool_calls,
                enabled=self._native_tool_early_stop, is_terminal=bool(chunk.is_terminal or driver.is_terminal(line, chunk)),
            ):
                _LOG.warning(
                    "%s req_id=%s count=%d", NATIVE_TOOL_EARLY_STOP_ERR,
                    getattr(self._ctx, "rid", "") or getattr(self._ctx, "turn_id", ""), len(chunk.tool_calls),
                )
                self._acc.err = NATIVE_TOOL_EARLY_STOP_ERR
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
        def check() -> bool:
            lane = self._reasoning_lane
            return (pre_write_check is None or pre_write_check()) and (lane is None or lane.verify_pre_write())
        if (err := read_resident_turn_stream(
            driver, transport, frame, idle_s, owns_slot=self._owns_slot, is_cancelled=self._cancelled,
            consume_line=self._consume_line, register_pgid=self._ctx.register_pgid,
            pre_write_check=check, on_activity=self._ctx.on_activity, timer=self._timer)) is not None:
            self._acc.err = err

    def fail(self, reason: str, *, error_kind: str = "") -> TurnResult:
        from dataclasses import replace
        result = error_result(self._acc, reason)
        from core.turn_error_outcome import is_early_stop_isolation_enabled
        eff_kind = error_kind or (NATIVE_TOOL_EARLY_STOP_ERR if NATIVE_TOOL_EARLY_STOP_ERR in (reason, result.err) and is_early_stop_isolation_enabled() else "")
        return replace(result, error_kind=eff_kind) if eff_kind else result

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
        req_id = str(getattr(self._ctx, "rid", "") or getattr(self._ctx, "req_id", ""))
        if self._timer is not None:
            self._timer.mark("turn_done")
            cur = self._usage_tracker.current if self._usage_tracker is not None else None
            if tline := format_timing_log_line(self._timer.finalize(), req_id=req_id, model=str(self._ctx.target_model or self._ctx.model), cache_read_tokens=cur.cache_read_tokens if cur is not None else None, enabled=True):
                _LOG.info("%s", tline)
        if self._usage_tracker is not None and self._turn_policy is not None and self._turn_policy.accel.timing_enabled:
            if uline := self._usage_tracker.format_usage_log_line(req_id=req_id):
                _LOG.info("%s", uline)
        return build_canonical_or_legacy_result(
            self._usage_tracker, acc, self._bridge, is_client_gone_err=is_client_disconnected_error,
        )
