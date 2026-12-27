"""Подготовка кадров и обработка одного хода резидентной сессии AGY."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Lock

from adapters.agy_live_bridge import build_agy_live_bridge
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_eligibility import encode_checked
from adapters.stdio_drivers.agy_stream_transport import (
    NdjsonLineBuffer, StreamAcc, WorkerTransport, emit_chunk, error_result, is_cancelled, merge_usage,
)
from core.agy_conversation_store import PromptCheckpoint
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta, shape_fingerprint
from core.agy_resident_home import PoolPolicy
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.stdio_resident.disconnect_guard import is_client_disconnected_error
from core.stdio_resident.protocol_driver import DecodedChunk
from core.stdio_resident.runtime_types import ResidentStreamError
from core.stdio_resident.terminal_reconcile import TerminalTextReconciler


@dataclass(frozen=True, slots=True)
class PoolFrame:
    reason: str
    frame: bytes = b""
    delta_len: int = 0


def turn_fingerprint(ctx: TurnContext) -> str:
    tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
    return shape_fingerprint(TurnShape(ctx.target_model or ctx.model, ctx.effort, ctx.cwd, ctx.emulate_tools, tools))


def cold_frame(ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> PoolFrame:
    encoded = encode_checked(ctx.prompt, driver, policy)
    return PoolFrame(encoded) if isinstance(encoded, str) else PoolFrame("ok", encoded)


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
    encoded = encode_checked(decision.delta, driver, policy)
    if isinstance(encoded, str):
        return PoolFrame(f"delta_{encoded}", delta_len=len(decision.delta))
    return PoolFrame("resumed", encoded, len(decision.delta))


def checkpoint_for(ctx: TurnContext, fingerprint: str, result: TurnResult) -> PromptCheckpoint | None:
    echo = build_echo(result.text, tool_calls=result.tool_calls)
    checkpoint = make_checkpoint(ctx.prompt, fingerprint, echo)
    return checkpoint if checkpoint.echo and checkpoint.digest else None


class PoolTurnStream:
    """Один ход с общей проверкой владения для дельт и финального flush."""

    def __init__(
        self, ctx: TurnContext, writer: StreamSink | None, emit_lock: Lock, owns_slot: Callable[[], bool],
    ) -> None:
        self._ctx, self._writer, self._emit_lock, self._owns_slot = ctx, writer, emit_lock, owns_slot
        self._acc = StreamAcc()
        self._reconciler = TerminalTextReconciler(enabled=True)
        self._bridge = build_agy_live_bridge(
            emulate_tools=True, sse_writer=self._emit_normalized, tool_schemas=ctx.tool_schemas,
            tool_choice=getattr(ctx, "tool_choice", None),
        ) if ctx.emulate_tools else None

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
        acc.usage, acc.err = merge_usage(chunk, acc.usage), chunk.error or acc.err
        chunk = self._reconciler.apply(chunk)
        if self._bridge is None:
            return emit_chunk(self._forward if self._writer is not None else None, chunk, acc)
        self._bridge.on_delta_tool_calls(chunk.tool_calls)
        try:
            if not self._bridge.on_sse_event("reasoning", chunk.reasoning):
                return False
            return self._bridge.on_sse_event("content", chunk.text)
        except ResidentStreamError as exc:
            if not acc.err or not is_client_disconnected_error(exc):
                raise
            return False

    def _consume_line(self, driver: AgyStreamJsonDriver, line: str) -> bool:
        if not line.strip():
            return True
        chunk = driver.decode_line(line)
        with self._emit_lock:
            if not self._owns_slot():
                self._acc.err = "aborted_or_evicted"
                return False
            if chunk is not None and not self._consume_chunk(chunk):
                return False
            self._acc.done = driver.is_terminal(line, chunk)
            return not self._acc.done

    def _cancelled(self) -> bool:
        return is_cancelled(self._ctx)

    def read(self, driver: AgyStreamJsonDriver, transport: WorkerTransport, frame: bytes, idle_s: float) -> None:
        buf, ctx = NdjsonLineBuffer(), self._ctx
        if not self._owns_slot():
            self._acc.err = "aborted_or_evicted"
            return
        if ctx.register_pgid is not None:
            ctx.register_pgid(transport.pgid)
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
        acc = self._acc
        if acc.err or not acc.done:
            return self.fail("aborted_or_incomplete")
        with self._emit_lock:
            if not self._owns_slot():
                return self.fail("aborted_or_evicted")
            if self._cancelled():
                return self.fail("cancelled")
            if self._bridge is not None:
                try:
                    final = self._bridge.finalize()
                except ResidentStreamError as exc:
                    if not acc.err or not is_client_disconnected_error(exc):
                        raise
                    return self.fail(acc.err)
                if acc.err:
                    return self.fail(acc.err)
                return replace(final, usage=acc.usage, zero_canon_clean_home=False)
        return TurnResult(
            state="done", rc=0, text="".join(acc.texts), reasoning="".join(acc.reasonings),
            usage=acc.usage, zero_canon_clean_home=False,
        )
