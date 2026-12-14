# fmt: off
"""Сеанс SSE: единый commit, доставка, журнал и мягкое завершение."""
# Legacy-фасад передаёт Any; приватные API переиспользуются по контракту извлечения.
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any, cast, final
from agy_runtime import effort_capability as _effort_cap
from agy_runtime.content_arbiter import _ContentArbiter
from core.agy_auth_metadata import AGY_SLOT_HEADER, is_safe_agy_slot_id
from agy_runtime.long_session_config import build_conv_headers, is_loopback_peer
from agy_runtime.midstream_resilience import _owner_time
from agy_runtime.stream_delivery_fsm import canonical_trace_key, filter_unemitted_retained, sanitizer_headers
from agy_runtime.stream_relay import StreamRelay
from agy_runtime.tool_progress import _ToolProgress
from core.bridge_response_seam import consume_turn_response_headers
from core.compaction_output_guard import CompactionOutputGuard
from core.content_delivery_tracker import ContentDeliveryTracker
from core.route_health_policy import redact_diagnostic_text
from core.stream_interruption_recovery import evaluate_graceful_interruption
from core.stream_resilience_policy import MidstreamStepLedger, UncommittedTurnBuffer, is_present, raise_error
from core.stream_resilience_runtime import EarlyCommitSinkCoordinator, StreamResilienceConfig
from core.tool_call_cap_policy import resolve_graceful_finish_reason
from core.sse_terminal_contract import (CommitState, EmissionState, TerminalErrorRecord, TerminalReasonCode, format_terminal_error_sse, format_terminal_log_fields, terminal_contract_enabled)
from core.sse_tool_delta_split import ToolDeltaLimitError, effective_wire_limits, iter_text_delta_frames, iter_tool_call_delta_frames, semantic_tool_delta_enabled

@final
class SseStreamSession:
    """Хранит исключительно состояние текущего HTTP-запроса."""
    def __init__( self, handler: Any, ctx: dict[str, Any], hooks: tuple[Any, ...],
    ) -> None:
        self.handler, self.ctx, self.hooks = handler, ctx, hooks
        self.config = ctx.get("resilience_config")
        if not self.config:
            self.config = StreamResilienceConfig.from_env()
        self.resilience = hooks[0]("AGY_BRIDGE_STREAM_RESILIENCE_ENABLED", True)
        ctx.update(stream_resilience_enabled=self.resilience, stream_committed=False,
            keepalive_cb=self.keepalive)
        self.delivery = ctx["delivery_tracker"] = ContentDeliveryTracker()
        ctx["recovery_feed"] = lambda text: self.stream_text(text)
        self.completion_id = f"chatcmpl-agy-{uuid.uuid4().hex[:12]}"
        self.created, self.disconnected = int(_owner_time(handler).time()), False
        self.relay = StreamRelay(getattr(handler, "wfile", None))
        handler._stream_relay = self.relay
        self.ledger = ctx.get("step_ledger")
        if not self.ledger:
            self.ledger = MidstreamStepLedger( self.config.ledger_max_entities,
                self.config.readonly_tools, self.config.mutating_tools, )
        ctx["step_ledger"] = self.ledger
        self.arbiter = _ContentArbiter(str(ctx.get("turn_id", "")))
        self.buffer = UncommittedTurnBuffer()
        self._compaction_guard = CompactionOutputGuard()
        self.progress = _ToolProgress(
            str(next(filter(None, (ctx.get("turn_id"),)), "")),
            str(next(filter(None, (ctx.get("conversation_id"),)), "")), )
        self.emitted_content = self.emitted_reasoning_or_tool = 0
        self.emitted_tool_calls = 0
        self.bytes_emitted = 0
        self.terminal_reason: TerminalReasonCode | None = None
        self.emission_state = EmissionState.NONE
        self.commit_state = CommitState.UNCOMMITTED
        self.coordinator = EarlyCommitSinkCoordinator(
            self, self.config, clock=_owner_time(handler).monotonic )
        self._emulate_tools = bool(ctx.get("emulate_tools"))
        self.emitted_stream_text = self.emitted_reasoning_text = self.fed_raw_text = ""
        self.emitted_tool_trace_keys: list[str] = []
        self.b05_skipped_chars = self.b05_flushed_tail_chars = 0
        self._tool_targets: tuple[Any, Any, Any] = (self.on_text, self.on_reasoning, self.on_calls)
        self._bind_stream_targets()
        ctx["finalize_timeout"] = self.finalize_stream
    def _bind_stream_targets(self, on_text: Any = None, on_reasoning: Any = None, on_calls: Any = None) -> None:
        if all((on_text, on_reasoning, on_calls)):
            self._tool_targets = (on_text, on_reasoning, on_calls)
        on_t, on_r, on_c = self._tool_targets
        self.tool_turn = None
        if self._emulate_tools and len(self.hooks) > 3:
            self.tool_turn = self.hooks[3](
                next(filter(None, (self.ctx.get("tools"),)), list[dict[str, Any]]()),
                on_t, on_r, on_c, )
            self.ctx.update(tool_stop=self.tool_turn.turn_complete, tool_calls_emitted=lambda: bool(self.tool_turn.calls),
                emitted_call_ids=lambda: [str(c.get("id", "")) for c in self.tool_turn.calls])
        self.stream_text = self._feed_tool_text if self.tool_turn is not None else on_t
        self.stream_reasoning = (
            self.tool_turn.feed_reasoning if self.tool_turn is not None else on_r )
    def _feed_tool_text(self, value: str) -> bool:
        if self.tool_turn is None:
            return self._tool_targets[0](value)
        ok = self.tool_turn.feed(value)
        if terminal_contract_enabled() and getattr(self.tool_turn, "terminal_reason", None):
            return self.fail_terminal(TerminalReasonCode.SSE_LIMIT_EXCEEDED)
        if ok:
            self.fed_raw_text += value
        return ok
    def reset_precommit_emitted(self) -> None:
        self._compaction_guard = CompactionOutputGuard()
        self.emitted_stream_text = self.emitted_reasoning_text = self.fed_raw_text = ""
        self.emitted_tool_trace_keys.clear()
        if self._emulate_tools and len(self.hooks) > 3:
            self._bind_stream_targets()
    @property
    def client_gone(self) -> bool:
        return self.disconnected
    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        turn_hdrs = consume_turn_response_headers()
        h = self.handler
        loopback = is_loopback_peer(h)
        raw_ctx_slot = self.ctx.get("docker_slot")
        slot = is_safe_agy_slot_id(raw_ctx_slot)
        slot_hdrs = {AGY_SLOT_HEADER: slot} if loopback and slot is not None else {}
        if raw_ctx_slot is None and loopback:
            slot_hdrs = turn_hdrs
        cid_pat = self.ctx.get("cid_re")
        pat = cid_pat if isinstance(cid_pat, re.Pattern) else re.compile(r"^[0-9a-f-]{8,64}$")
        conv_hdrs = {**build_conv_headers(
            next(filter(None, (self.ctx.get("conversation_id"), getattr(h, "_observed_cid", ""))), ""),
            pat,
            peer_is_loopback=loopback, config_path=self.ctx.get("dynamic_config_path"),
        ), **_effort_cap.response_headers(self.ctx.get("effort_telemetry"), h.client_address[0] if getattr(h, "client_address", None) else "")}
        conv_seen = {k.lower() for k in conv_hdrs}
        conv_hdrs.update((k, v) for k, v in slot_hdrs.items() if k.lower() not in conv_seen)
        seen = {k.lower() for k, _ in headers}
        extra = [(k, v) for k, v in conv_hdrs.items() if not seen.__contains__(k.lower())]
        seen.update(k.lower() for k, _ in extra)
        extra.extend( (k, v) for k, v in sanitizer_headers(self.tool_turn is not None)
            if not seen.__contains__(k.lower()) )
        try:
            h.send_response(status)
            for key, value in ( *headers, *extra, ("Cache-Control", "no-cache"),
                ("X-Accel-Buffering", "no"), ):
                h.send_header(key, value)
            h.end_headers()
            self.ctx["stream_committed"] = h.close_connection = True
            initial = self.chunk({"role": "assistant", "content": ""})
            if not h._emit(initial):
                raise_error(BrokenPipeError())
            self.bytes_emitted += len(initial.encode("utf-8"))
            self.delivery.mark_keepalive()
        except OSError as exc:
            self.mark_client_disconnected()
            raise BrokenPipeError from exc
    def write(self, data: bytes) -> bool:
        if self.disconnected:
            self.mark_client_disconnected()
            return False
        try:
            ok = self.handler._emit(data.decode("utf-8"))
        except OSError:
            self.mark_client_disconnected()
            raise
        if not ok:
            self.mark_client_disconnected()
            if self.resilience:
                raise_error(BrokenPipeError())
        if ok:
            self.bytes_emitted += len(data)
        return ok
    def chunk(self, delta: dict[str, Any], finish: Any = None, **extras: Any) -> str:
        body = dict( id=self.completion_id, object="chat.completion.chunk",
            created=self.created, model=self.ctx["model"],
            choices=[dict(index=0, delta=delta, finish_reason=finish)], )
        body.update( { k: v for k, v in extras.items() if is_present(v)
                if (bool(v) if isinstance(v, str) else True) } )
        return "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
    def terminal_record(self) -> TerminalErrorRecord:
        return TerminalErrorRecord(reason_code=self.terminal_reason or TerminalReasonCode.UPSTREAM_PERMANENT,
            emission_state=self.emission_state, commit_state=self.commit_state,
            bytes_emitted=self.bytes_emitted, req_id=str(self.ctx.get("req_id") or ""),
            operation_id=str(self.ctx.get("turn_id", "")), attempt=int(self.ctx.get("attempt_index", 0)) + 1)
    def mark_client_disconnected(self) -> None:
        self.disconnected = True
        if terminal_contract_enabled():
            _ = self.fail_terminal(TerminalReasonCode.CLIENT_DISCONNECTED)
    def fail_terminal(self, reason: TerminalReasonCode) -> bool:
        if self.terminal_reason is None:
            self.terminal_reason = reason
            record = self.terminal_record()
            self.hooks[1](json.dumps(format_terminal_log_fields(record)))
            if reason != TerminalReasonCode.CLIENT_DISCONNECTED and not self.disconnected:
                _ = self.coordinator.emit_terminal_frame(format_terminal_error_sse(record).encode("utf-8"))
            self.disconnected |= self.coordinator.cancelled
        return False
    def emit(self, data: str) -> bool:
        if self.disconnected:
            self.mark_client_disconnected()
            return False
        raw = data.encode("utf-8")
        ok = self.coordinator.emit_chunk(raw)
        if terminal_contract_enabled() and self.coordinator.wire_limit_exceeded:
            return self.fail_terminal(TerminalReasonCode.SSE_LIMIT_EXCEEDED)
        if self.coordinator.cancelled and not self.coordinator.wire_limit_exceeded:
            self.mark_client_disconnected()
        elif self.resilience:
            self.disconnected |= not ok
        return ok
    def commit(self) -> bool:
        if terminal_contract_enabled() and self.terminal_reason is not None:
            return False
        ok = self.coordinator.start_headers()
        if self.coordinator.cancelled and not self.coordinator.wire_limit_exceeded:
            self.mark_client_disconnected()
        else:
            self.disconnected |= not ok
        return ok
    def _delta(self, value: Any, channel: str) -> bool:
        if channel == "content" and isinstance(value, str):
            value = self._compaction_guard.feed(value)
            if value == "":
                return not self.disconnected
        if self.resilience and not value:
            return not self.disconnected
        return self._send_delta(value, channel)
    def _send_delta(self, value: Any, channel: str) -> bool:
        """Отправляет delta-чанк с обновлением EmissionState и CommitState."""
        self.emission_state = dict(content=EmissionState.CONTENT, reasoning_content=EmissionState.REASONING,
                                   tool_calls=EmissionState.TOOL_CALL)[channel]
        self.commit_state = CommitState.PUBLISH_INTENT
        split = semantic_tool_delta_enabled() and channel in ("content", "reasoning_content") and isinstance(value, str)
        limits = effective_wire_limits() if split else None
        frames = (iter_text_delta_frames(channel, value, self.chunk, limits.max_line_bytes, limits.max_event_bytes)
                  if limits else iter(((self.chunk({channel: value}), value),)))
        try:
            for frame, piece in frames:
                self.commit_state = CommitState.PUBLISH_INTENT
                if not self.emit(frame):
                    return False
                self.commit_state = CommitState.PUBLISHED
                self._track(piece, channel)
                if channel == "content" and isinstance(piece, str):
                    self.emitted_stream_text += piece
                elif channel == "reasoning_content" and isinstance(piece, str):
                    self.emitted_reasoning_text += piece
        except ToolDeltaLimitError:
            if split and terminal_contract_enabled():
                return self.fail_terminal(TerminalReasonCode.SSE_LIMIT_EXCEEDED)
            raise
        if bool(value.strip()) if isinstance(value, str) else True:
            self._count_delta(value, channel)
        return True
    def flush_compaction_guard(self) -> bool:
        tail = self._compaction_guard.flush()
        return self._send_delta(tail, "content") if tail and not self.disconnected else not self.disconnected
    def _track(self, value: Any, channel: str) -> None:
        if channel == "tool_calls":
            self.delivery.mark_tool_calls(len(value))
        else:
            dict(content=self.delivery.mark_content).get(channel, self.delivery.mark_reasoning)(value)
    def _count_delta(self, value: Any, channel: str) -> None:
        if dict(content=True).get(channel, False):
            self.emitted_content += len(value.strip())
        else:
            self.emitted_reasoning_or_tool += 1
            self.emitted_tool_calls += int(dict(tool_calls=True).get(channel, False))
    def on_text(self, value: str) -> bool:
        return self._delta(value, "content")
    def on_reasoning(self, value: str) -> bool:
        return self._delta(value, "reasoning_content")
    def on_calls(self, calls: list[dict[str, Any]]) -> bool:
        if not semantic_tool_delta_enabled():
            return self._delta(calls, "tool_calls")
        limits = effective_wire_limits()
        self.emission_state = EmissionState.TOOL_CALL
        self.commit_state = CommitState.PUBLISH_INTENT
        try:
            for frame in iter_tool_call_delta_frames(calls, self.chunk, limits.max_line_bytes, limits.max_event_bytes):
                if not self.emit(frame):
                    return False
                self.commit_state = CommitState.PUBLISHED
        except ToolDeltaLimitError:
            if terminal_contract_enabled():
                return self.fail_terminal(TerminalReasonCode.SSE_LIMIT_EXCEEDED)
            raise
        except ValueError:
            if terminal_contract_enabled():
                return self.fail_terminal(TerminalReasonCode.TOOL_PARSE_ERROR)
            raise
        self.delivery.mark_tool_calls(len(calls))
        self._count_delta(calls, "tool_calls")
        return True
    def on_tool_trace(self, event: dict[str, Any]) -> bool:
        if self.tool_turn:
            self.tool_turn.notify_activity()
        self.delivery.mark_tool_event()
        if self.resilience:
            self.ctx["tool_activity"] = True
        ok = True
        phase = str(event.get("phase") or "done").strip().lower()
        if phase == "start":
            want_trace = bool(
                self.hooks[0]("emit_tool_trace")
                and self.hooks[0]("emit_tool_start_trace", False)
            )
        else:
            want_trace = bool(self.hooks[0]("emit_tool_trace"))
        if want_trace:
            marker = self.progress.marker(event, commit=False)
            if is_present(marker):
                channel_fn = self.ctx.get("tool_trace_channel_fn")
                env_channel = os.environ.get("AGY_BRIDGE_TOOL_TRACE_CHANNEL", "").strip().lower()
                channel = (
                    (env_channel if env_channel in ("content", "reasoning") else None)
                    or getattr(self, "tool_trace_channel", None)
                    or (self.config.get("tool_trace_channel") if isinstance(self.config, dict) else getattr(self.config, "tool_trace_channel", None))
                    or (channel_fn() if callable(channel_fn) else None)
                    or "reasoning"
                )
                if str(channel).strip().lower() == "content":
                    clean_marker = f"\n\n{marker.strip()}\n\n"
                    ok = self.on_text(clean_marker)
                else:
                    ok = self.on_reasoning(marker)
                if ok:
                    self.progress.commit()
                    if phase != "start":
                        self.emitted_tool_trace_keys.append(canonical_trace_key(event))
        return ok
    def keepalive(self) -> bool:
        if self.disconnected:
            self.mark_client_disconnected()
            return False
        if terminal_contract_enabled() and self.terminal_reason is not None:
            return False
        ok = not self.disconnected
        if any((self.ctx["stream_committed"], self.ctx.get("step_job_id"))):
            ok = self.coordinator.write_keepalive()
            if ok:
                self.delivery.mark_keepalive()
        if self.coordinator.cancelled and not self.coordinator.wire_limit_exceeded:
            self.mark_client_disconnected()
        elif self.resilience:
            self.disconnected |= not ok
        return ok
    def handle_step_event(self, kind: str, event: dict[str, Any]) -> bool:
        idx = event.get("step_index", event.get("step_idx"))
        ok = True
        if self.ledger.should_forward_step(idx):
            ok = self._forward_step(kind, event, idx)
        return ok
    def _forward_step(self, kind: str, event: dict[str, Any], idx: Any) -> bool:
        _ = self.ledger.pin_active_step(event)
        ok = True
        if dict.fromkeys(("tool_use", "tool_result"), True).get(kind, False):
            _ = self.ledger.record_tool_event(dict(event, type=kind))
        else:
            text = cast( object, self.arbiter.offer( str(event.get("source", "stdout")),
                    idx, str(event.get("text", event.get("content", ""))), ), )
            callback = dict(reasoning=self.stream_reasoning).get(kind, self.stream_text)
            if isinstance(text, str):
                ok = callback(text)
        return ok
    def close_interrupted(self, out: dict[str, Any]) -> None:
        opened = bool(
            self.tool_turn._normalizer.has_open_tool_call() if self.tool_turn else False
        )
        decision = evaluate_graceful_interruption( error_text=out.get("err"),
            delivered_content=bool(self.emitted_content), delivered_reasoning=bool(
                self.emitted_reasoning_or_tool - self.emitted_tool_calls ),
            delivered_tool_calls=any((self.emitted_tool_calls, out.get("tool_calls"))),
            has_unclosed_tool_call=opened,
            graceful_enabled=self.hooks[0]("graceful_interruption_on_partial", True), )
        if decision.should_gracefully_close:
            self._close_partial(out, decision)
    def _close_partial(self, out: dict[str, Any], decision: Any) -> None:
        self.handler._arm_flush_window(self.ctx)
        if self.tool_turn:
            self.tool_turn.finish()
        callback = dict(content=self.on_text).get(str(decision.target_channel), self.on_reasoning)
        ok = callback(decision.notice_text)
        if ok:
            ok = self.commit()
        if ok:
            cid = str(next(filter(None, (out.get("conversation_id"),)), ""))
            has_calls = any((self.emitted_tool_calls, getattr(self.tool_turn, "calls", None)))
            configured = str(getattr(decision, "finish_reason", "") or self.hooks[2]())
            finish_reason = resolve_graceful_finish_reason(configured, has_calls=has_calls)
            ok = self.flush_compaction_guard() and self.emit(self.chunk({}, finish_reason, conversation_id=cid))
        if ok:
            _ = self.emit("data: [DONE]\n\n")
        out.update(state="done", rc=0, err="", graceful_interruption_closed=True, graceful_done=True)
        self.hooks[1](f"stream-graceful-interruption target={decision.target_channel}")
    def finalize_timeout(self, out: dict[str, Any]) -> None:
        eligible = all( ( not out.get("graceful_done"),
                dict(timeout=True, idle_timeout=True).get(str(out.get("state")), False),
                self.hooks[0]("graceful_timeout_on_partial"), ) )
        if eligible:
            self._finalize_partial_timeout(out)
    def _finalize_partial_timeout(self, out: dict[str, Any]) -> None:
        retained: list[tuple[str, Any]] = list(
            next(filter(None, (out.get("retained_events"),)), ()) )
        text = "".join(str(p) for k, p in retained if dict(text=True).get(k, False))
        if any((self.emitted_content, self.emitted_reasoning_or_tool, text.strip())):
            self._flush_partial_timeout(out, retained)
    def _timeout_emitted_text(self, has_open: bool) -> str:
        if self.tool_turn is None or not self.fed_raw_text:
            return self.emitted_stream_text
        return self.fed_raw_text if any((self.emitted_stream_text, self.emitted_tool_calls, has_open)) else self.emitted_stream_text
    def _flush_retained(self, retained: Any) -> bool:
        ok = True
        callbacks = dict(text=self._feed_tool_text if self.tool_turn is not None else self.on_text,
            reasoning=self.tool_turn.feed_reasoning if self.tool_turn is not None else self.on_reasoning,
            tool_trace=self.on_tool_trace, )
        for kind, payload in retained:
            callback = callbacks.get(kind)
            if callback:
                ok = callback(payload if kind == "tool_trace" else str(payload))
            if not ok:
                return False
        return ok
    def _flush_partial_timeout(self, out: dict[str, Any], retained: Any) -> None:
        self.handler._arm_flush_window(self.ctx)
        open_fn = getattr(getattr(self.tool_turn, "_normalizer", None), "has_open_tool_call", None)
        has_open = bool(open_fn()) if callable(open_fn) else False
        emitted_text = self._timeout_emitted_text(has_open)
        retained, skipped = filter_unemitted_retained(retained, emitted_content=emitted_text,
            emitted_reasoning=self.emitted_reasoning_text, emitted_tool_traces=self.emitted_tool_trace_keys)
        rem_text = "".join(str(p) for k, p in retained if k == "text")
        if has_open and "<tool_call>" in rem_text.split("</tool_call>", 1)[0]:
            self._bind_stream_targets()
        self.b05_skipped_chars += skipped
        self.b05_flushed_tail_chars += sum(len(str(p)) for k, p in retained if k in ("text", "reasoning"))
        ok = self._flush_retained(retained)
        if all((ok, self.tool_turn)):
            self.tool_turn.finish()
            ok = self.tool_turn.ok
        reason = str(out.get("state"))
        if ok:
            ok = self.commit()
            if ok:
                ok = self.emit(self.chunk({"content": self.handler._graceful_notice(reason, out.get("timeout_limit_s"))}))
        if ok:
            cid = str(next(filter(None, (out.get("conversation_id"),)), ""))
            has_calls = any((self.emitted_tool_calls, getattr(self.tool_turn, "calls", None)))
            finish_reason = resolve_graceful_finish_reason(str(self.hooks[2]()), has_calls=has_calls)
            ok = self.flush_compaction_guard() and self.emit(self.chunk({}, finish_reason, conversation_id=cid))
        if ok:
            _ = self.emit("data: [DONE]\n\n")
        out["graceful_done"] = True
        self.hooks[1](f"graceful-timeout state={reason} mode=sse ok={int(bool(ok))}")
    def finalize_stream(self, out: dict[str, Any]) -> None:
        if dict(agy_error=True, pump_error=True).get(str(out.get("state")), False):
            self.close_interrupted(out)
        else:
            self.finalize_timeout(out)
    def error_chunk(self, error: dict[str, Any], usage: dict[str, Any] | None = None) -> str:
        clean = { k: redact_diagnostic_text(v) if isinstance(v, str) else v
            for k, v in error.items() }
        data = "data: " + json.dumps({"error": clean}, ensure_ascii=False) + "\n\n"
        if self.resilience:
            data = self.chunk({}, "stop", error=clean, usage=usage)
        return data

def keepalive(ctx: dict[str, Any]) -> bool:
    return bool(ctx["keepalive_cb"]())


def retry_after_headers(out: dict[str, Any], err: Any) -> dict[str, str] | None:
    if not isinstance(err, dict) or err.get("type") != "overloaded":
        return None
    raw = out.get("retry_after_s")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not (0 < raw < float("inf")):
        return None
    return {"Retry-After": str(max(1, -int(-min(float(raw), 86400.0) // 1)))}
