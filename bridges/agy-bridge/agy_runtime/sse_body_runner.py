# fmt: off
# ruff: noqa: E501
"""Оркестрация SSE: публикация границ хода, безопасный replay и единый финал."""
# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
from __future__ import annotations
import json
import threading
from typing import Any, Callable, final
from agy_runtime import activity_runtime
from agy_runtime.explicit_turn_commit import abort_explicit_turn_safe, finalize_deferred_explicit_turn
from agy_runtime.midstream_resilience import AgyToolTraceCollector, _owner_time
from agy_runtime.sse_stream_helpers import SseStreamSession, retry_after_headers
from core.route_health_policy import redact_diagnostic_text
from core.agy_capacity_guard import CAPACITY_REASON
from core.usage_wire import positive_wire_usage
from core.tool_channel_fsm import normalize_staged_fragments
from core.tool_call_cap_policy import resolve_tool_turn_finish_reason
from core.tool_turn_settle_policy import SettleDecision, resolve_tool_turn_stop
from core.stream_activity_policy import SlidingActivityWindow, build_final_outcome
from agy_runtime.loss_receipt_context import usage_chunk_due
from core.stream_resilience_policy import can_safely_replay_turn, is_present, is_uncommitted_step
from core.stream_resilience_runtime import MidstreamReplayOrchestrator
from core.agy_flag_config import read_agy_flag_bool
from core.sse_terminal_contract import terminal_contract_enabled, TerminalErrorRecord, TerminalReasonCode, EmissionState, CommitState, format_terminal_error_sse
from agy_runtime.stream_delivery_fsm import DeliveryEvent, DeliveryEventKind, DeliveryPhase, TurnSummaryMetrics, can_retry_after_failure, canonical_trace_key, format_turn_summary, initial_delivery_state, is_precommit_hold_exceeded, mark_sent, next_retry_epoch, step_delivery
_attempt_scope = threading.local()
def current_attempt_index() -> int:
    return getattr(_attempt_scope, "index", -1)
def invoke_at_attempt[T](index: int, invoke: Callable[[], T]) -> T:
    previous_index, _attempt_scope.index = current_attempt_index(), index if type(index) is int else -1
    try:
        return invoke()
    finally:
        _attempt_scope.index = previous_index
@final
class _SseBodyRunner:
    def __init__(self, session: SseStreamSession) -> None:
        self.s, self.time = session, _owner_time(session.handler)
        self.replay = MidstreamReplayOrchestrator(session.config, clock=self.time.monotonic, sleeper=self.time.sleep)
        self.replay.buffer, self.collector = session.buffer, AgyToolTraceCollector(session.ledger)
        self.buffering = self.progressive = self._post_live_replay_attempted = self._direct_finalize = False
        self.delivery_fsm, self._pending_traces, self._delivery_seq = initial_delivery_state(False), [], 0
        self._turn_started_at, self._ttft_ms, self.deadline = self.time.monotonic(), None, float("inf")
        self.cid = str(next(filter(None, (session.ctx.get("conversation_id"),)), ""))
        self._last_out: dict[str, Any] = {}
        self._activity_window: SlidingActivityWindow | None = None
        self._activity_runtime: activity_runtime.ActivityRuntime | None = None
        self._attempt_started_at, self._attempt_budget, self.stop = 0.0, 0.0, None
    def _note_progress(self, kind: str, payload: object) -> None:
        runtime = getattr(self, "_activity_runtime", None)
        if is_present(runtime):
            _ = runtime.record_signal(kind, payload, self.time.monotonic())
            self.deadline = runtime.current_deadline()
    def stage(self, value: str, channel: str = "content") -> bool:
        try:
            payload = json.loads(value) if channel == "tool_calls" else value
        except (ValueError, TypeError):
            payload = None if channel == "tool_calls" else value.strip()
        self._note_progress(channel, payload if payload is not None else value.strip())
        bad_tc = channel == "tool_calls" and not isinstance(payload, list)
        if self.cancelled() or bad_tc:
            return False
        wire_val = payload if channel == "tool_calls" else value
        if getattr(self, "_direct_finalize", False):
            return self._deliver_direct(wire_val, channel)
        if getattr(self, "progressive", False):
            now_ms = self.time.monotonic() * 1000
            if not self._enforce_precommit_hold(now_ms):
                return False
            kind = dict(tool_calls=DeliveryEventKind.TOOL_CALLS, reasoning_content=DeliveryEventKind.REASONING).get(channel, DeliveryEventKind.CONTENT)
            deliverable = bool(payload) if channel == "tool_calls" else bool(value.strip())
            self.delivery_fsm, actions = step_delivery(self.delivery_fsm, DeliveryEvent(epoch=self.delivery_fsm.epoch, seq=self._delivery_seq, kind=kind, channel=channel, payload=value, deliverable=deliverable, now_ms=now_ms))
            act = actions[0].kind if actions else "drop_stale"
            if act in ("flush_and_emit", "emit"):
                ok = (act != "flush_and_emit" or self._flush_precommit()) and self._deliver_direct(wire_val, channel)
                if ok:
                    self._mark_wire_sent()
                    ok = self._drain_traces()
                return ok
            if act != "stage":
                return False
        self.s.buffer.stage_fragment(value, channel)
        return self.s.commit()
    def _enforce_precommit_hold(self, now_ms: float) -> bool:
        if not is_precommit_hold_exceeded(self.delivery_fsm, now_ms):
            return True
        if not self._flush_precommit():
            return False
        if self.delivery_fsm.phase is DeliveryPhase.PRECOMMIT:
            self._mark_wire_sent()
        return self._drain_traces()
    def _mark_wire_sent(self) -> None:
        self.delivery_fsm, self._delivery_seq = mark_sent(self.delivery_fsm, self._delivery_seq), self._delivery_seq + 1
        self._ttft_ms = (self.time.monotonic() - self._turn_started_at) * 1000 if self._ttft_ms is None else self._ttft_ms
        self.s.ledger.client_delivery_reconciled = False
    def _flush_precommit(self) -> bool:
        for channel, value in normalize_staged_fragments(self.s.buffer.commit_fragments()):
            if self.cancelled() or self.expired() or not self._deliver_direct(json.loads(value) if channel == "tool_calls" else value, channel):
                return False
            self._mark_wire_sent()
        return True
    def _deliver_direct(self, value: Any, channel: str) -> bool:
        fn = dict(content=self.s.on_text, reasoning_content=self.s.on_reasoning, tool_calls=self.s.on_calls).get(channel)
        return fn(value) if fn else False
    def _drain_traces(self, *, force: bool = False) -> bool:
        if not force and not self.delivery_fsm.wire_committed:
            return True
        pending, self._pending_traces = list(self._pending_traces), []
        for event in pending:
            if self.cancelled() or (not force and self.expired()) or (self.s.ledger.should_forward_step(event.get("step_index")) and not self.s.on_tool_trace(event)):
                return False
        return True
    def stage_reasoning(self, value: str) -> bool: return self.stage(value, "reasoning_content")
    def stage_calls(self, value: list[dict[str, Any]]) -> bool: return self.stage(json.dumps(value, ensure_ascii=False), "tool_calls")
    def cancelled(self) -> bool: return self.s.disconnected
    def keepalive(self) -> bool: return self._deliver(self.s.keepalive)
    def text(self, value: str) -> bool:
        self._note_progress("content", value)
        return self._deliver(self.s.stream_text, value)
    def reasoning(self, value: str) -> bool:
        self._note_progress("reasoning", value)
        return self._deliver(self.s.stream_reasoning, value)
    def _deliver(self, callback: Any, *args: Any) -> bool:
        return callback(*args) if not self.expired() else False
    def expired(self) -> bool: return self.time.monotonic() >= self.deadline
    def trace(self, event: dict[str, Any]) -> bool:
        self._note_progress("tool_calls", event)
        forward = self.s.ledger.should_forward_step(event.get("step_index"))
        if all((self.buffering, forward)):
            self.collector.on_record(dict(event, tool_name=event.get("tool_name", event.get("name")), type=event.get("type", "tool_result")))
        if getattr(self, "progressive", False):
            now_ms = self.time.monotonic() * 1000
            if not self._enforce_precommit_hold(now_ms):
                return False
            if not forward:
                return True
            self.delivery_fsm, actions = step_delivery(self.delivery_fsm, DeliveryEvent(epoch=self.delivery_fsm.epoch, seq=self._delivery_seq, kind=DeliveryEventKind.TOOL_TRACE, channel="tool_trace", payload="", now_ms=now_ms))
            act = actions[0].kind if actions else "drop_stale"
            if act == "emit":
                return not self.expired() and not self.cancelled() and self.s.on_tool_trace(event)
            return (self._pending_traces.append(event) is None) if act == "stage" else False
        ok = True
        if any((not self.buffering, forward)):
            ok = self.s.on_tool_trace(event) if not self.expired() else False
        return ok
    def prepare_buffer(self) -> None: self.s._bind_stream_targets(self.stage, self.stage_reasoning, self.stage_calls)
    def tool_stop(self) -> bool:
        return self.expired() or bool(self.stop and self.stop())
    def settle_decision(self, *, proc_exited: bool = False, result_received: bool = False) -> SettleDecision:
        res = SettleDecision("forced_stop", True, True, False)
        if not self.expired():
            got = resolve_tool_turn_stop(self.stop, proc_exited=proc_exited, result_received=result_received)
            res = got if isinstance(got, SettleDecision) else SettleDecision("continue", False, False, False)
        return res
    def recovery_snapshot(self) -> str:
        owner = getattr(self.stop, "__self__", None)
        snapshot = getattr(owner, "recovery_snapshot", None)
        try:
            return str(snapshot()) if callable(snapshot) else ("closed" if self.stop is None else "unknown")
        except Exception:
            return "unknown"
    def attempt(self, index: int, budget: float) -> dict[str, Any]:
        s, ctx, prev_stop = self.s, self.s.ctx, self.stop
        ctx["attempt_index"] = index
        self._activity_window = self._activity_runtime = None
        self._attempt_started_at, self._attempt_budget = self.time.monotonic(), budget
        if index > 0:
            if not can_retry_after_failure(self.delivery_fsm):
                self._post_live_replay_attempted = True
                return dict(self._last_out) if self._last_out else dict(state="pump_error", rc=1, err="post_live_replay_blocked")
            s.buffer.rollback_uncommitted()
            if self.progressive:
                self.delivery_fsm = next_retry_epoch(self.delivery_fsm, self.time.monotonic() * 1000)
                s.reset_precommit_emitted()
                self._pending_traces.clear()
        if self.buffering:
            self.prepare_buffer()
            ctx.update(conversation_id=self.cid, attempt_budget_s=budget, attempt_index=index)
            self.deadline = self._attempt_started_at + budget if s.config.flag_enabled("midstream_retry_enabled") else float("inf")
        if s.config.flag_enabled("sliding_activity_window_enabled"):
            self._activity_window = self.replay.arm_attempt(budget)
            self._activity_runtime = activity_runtime.ActivityRuntime(self._activity_window)
            self.deadline = self._activity_runtime.current_deadline()
        ctx["activity_runtime"] = self._activity_runtime
        self.stop = stop = ctx.get("tool_stop")
        if self.buffering:
            ctx["tool_stop"] = self.tool_stop
        try:
            out = invoke_at_attempt(index, self._invoke)
        finally:
            self.deadline = float("inf")
            _ = ctx.pop("activity_runtime", None)
            self.stop = prev_stop
            if not is_present(stop):
                _ = ctx.pop("tool_stop", None)
            else:
                ctx["tool_stop"] = stop
        self._last_out = out
        if self.buffering:
            self.reconcile_trace(out)
        return out
    def _invoke(self) -> dict[str, Any]:
        s, ready = self.s, threading.Event()
        watcher = threading.Thread(target=s.coordinator.await_headers_or_flush, args=(ready,), daemon=True, name="agy-precommit")
        watcher.start()
        done_log = activity_runtime.defer_done(s.handler)
        try:
            out = s.handler._run_once(s.ctx, self.text, self.trace, self.reasoning, self.keepalive)
        except BaseException as exc:
            activity_runtime.clear_handler(s.handler, done_log)
            self._log_final(self._outcome(dict(state="error", rc=1, err=redact_diagnostic_text(str(exc)))))
            raise
        finally:
            ready.set()
            watcher.join()
            activity_runtime.clear_handler(s.handler, done_log)
        out = self._outcome(out)
        self._log_final(out)
        return out
    def _outcome(self, out: dict[str, Any]) -> dict[str, Any]:
        if getattr(self.s, "terminal_reason", None) is not None and not self.s.disconnected:
            return dict(out, state=self.s.terminal_reason.value.lower(), rc=1, err=self.s.terminal_reason.value)
        if terminal_contract_enabled() and not self.s.coordinator.wire_limit_exceeded and (self.s.disconnected or self.s.coordinator.cancelled or out.get("state") in ("client_gone", "client_disconnected")):
            self.s.mark_client_disconnected()
            return dict(out, state="client_gone", rc=1)
        runtime = getattr(self, "_activity_runtime", None)
        if is_present(runtime):
            success = {("done", 0, True): True}.get((out.get("state"), out.get("rc"), any((out.get("text"), out.get("reasoning")))), False)
            snapshot = runtime.mark_completed(self.time.monotonic(), succeeded=success)
            return dict(out, **build_final_outcome(out, snapshot, req_id=str(self.s.ctx.get("tag", "")), cid=self.cid))
        if all((self.expired(), not self.cancelled())):
            out.update(state="timeout", rc=124, err="retry_budget_exhausted", timeout_limit_s=self._attempt_budget)
        return out
    def _log_final(self, out: dict[str, Any]) -> None:
        log = getattr(self.s.handler, "_log_done", None)
        if callable(log):
            log(str(self.s.ctx.get("model", "")), out, self._attempt_started_at, str(self.s.ctx.get("tag", "")))
    def reconcile_trace(self, out: dict[str, Any]) -> None:
        ledger, cid, snapshot = self.s.ledger, str(next(filter(None, (out.get("conversation_id"),)), self.cid)), out.get("trace_snapshot")
        terminal = dict(first_token_timeout=True, first_event_timeout=True).get(str(out.get("state")), False)
        valid = all((bool(cid.strip()), any((not self.cid, cid == self.cid)), is_uncommitted_step(ledger._active, ledger.last_committed_step_idx), not terminal, snapshot == ledger.snapshot())) and can_safely_replay_turn(snapshot, ledger.last_committed_step_idx)
        if not valid:
            ledger.trace_complete = False
        self.cid = cid
    def drain(self) -> bool:
        s = self.s
        if is_present(s.tool_turn):
            settle_fn = getattr(s.tool_turn, "settle_decision", None)
            dec = settle_fn() if callable(settle_fn) else None
            if dec is None or getattr(dec, "dispatch_allowed", True):
                s.tool_turn.finish()
                if not s.tool_turn.error and callable(settle_fn) and getattr(dec, "action", "") != "forced_stop":
                    dec = settle_fn(proc_exited=True, result_received=True)
            if s.tool_turn.error or (dec is not None and not getattr(dec, "dispatch_allowed", True)):
                s.buffer.rollback_uncommitted()
                return True
        callbacks, pending, ok = dict(content=s.on_text, reasoning_content=s.on_reasoning), normalize_staged_fragments(s.buffer.commit_fragments()), True
        for channel, value in pending:
            ok = dict(callbacks, tool_calls=lambda v: s.on_calls(json.loads(v)))[channel](value)
            if not ok:
                s.ledger.client_delivery_reconciled = False
                break
        if ok and getattr(self, "_pending_traces", None):
            ok = self._drain_traces(force=True)
        if getattr(self, "progressive", False) and not self.delivery_fsm.wire_committed and any((s.emitted_content, s.emitted_reasoning_or_tool)):
            self._mark_wire_sent()
        if all((ok, pending, s.ledger._active >= 0)):
            _ = s.ledger.mark_step_completed(s.ledger._active)
        return ok
    def run(self) -> None:
        s, ctx = self.s, self.s.ctx
        self.progressive = read_agy_flag_bool("BRIDGE_AGY_PROGRESSIVE_COMMIT_ENABLED", default=False)
        self.delivery_fsm = initial_delivery_state(self.progressive, precommit_started_ms=self._turn_started_at * 1000)
        self.buffering = any((self.progressive, s.config.flag_enabled("midstream_retry_enabled"), s.config.flag_enabled("tool_rollback_enabled")))
        try:
            allowed = True if any((s.resilience, ctx.get("step_job_id"))) else s.commit()
            if allowed:
                self._run_body()
        finally:
            if ctx.get("defer_explicit_finalize"):
                abort_explicit_turn_safe(ctx.get("explicit_adapter"), ctx.get("explicit_state"), post_spawn=True)
            ctx["finalize_timeout"] = s.finalize_stream
            s.coordinator.close()
            s.relay.close()
    def _run_body(self) -> None:
        s, ctx = self.s, self.s.ctx
        proceed = True
        if self.buffering:
            ctx["finalize_timeout"] = lambda _out: None
            out = dict(self.replay.run_with_resilience(self.attempt, s.ledger, s.keepalive, self.cancelled))
            if all((dict(cancelled=True).get(str(out.get("state")), False), not self.cancelled())):
                out = (self._last_out if self._last_out else dict(state="pump_error", rc=1, err="retry cancelled"))
            success = out.get("state") == "done"
            if all((success, out.get("rc") == 0)):
                if not self.cancelled():
                    proceed = self.drain()
            else:
                raw_ret = out.get("retained_events")
                can_graceful = self.progressive and out.get("state") in ("timeout", "idle_timeout") and s.hooks[0]("graceful_timeout_on_partial") and isinstance(raw_ret, (list, tuple)) and any(k == "text" and str(p).strip() for k, p in raw_ret)
                if self.delivery_fsm.wire_committed:
                    s.ledger.client_delivery_reconciled = False
                elif not can_graceful:
                    s.buffer.rollback_uncommitted()
                    _ = out.pop("retained_events", None)
                    self._pending_traces.clear()
        else:
            out = self.attempt(0, self.replay.attempt_budget_s(0) if s.config.flag_enabled("sliding_activity_window_enabled") else s.config.first_event_timeout_s)
        if getattr(s, "terminal_reason", None) is not None and not s.disconnected:
            out = self._outcome(out)
            proceed = False
        if proceed:
            if any((self.cancelled(), dict(client_gone=True).get(str(out.get("state")), False))):
                s.hooks[1]("client gone mid-stream, child killed")
            else:
                if self.progressive and not self.delivery_fsm.wire_committed and self._flush_precommit():
                    _ = self._drain_traces(force=out.get("state") == "done")
                raw_ret2 = out.get("retained_events")
                if self.progressive and self._pending_traces and not self.delivery_fsm.wire_committed and out.get("state") in ("timeout", "idle_timeout") and isinstance(raw_ret2, (list, tuple)) and any(k == "text" and str(p).strip() for k, p in raw_ret2):
                    seen = {canonical_trace_key(p) for k, p in raw_ret2 if k == "tool_trace"} | set(s.emitted_tool_trace_keys)
                    traces, self._pending_traces = [ev for ev in self._pending_traces if s.ledger.should_forward_step(ev.get("step_index")) and canonical_trace_key(ev) not in seen], []
                    out["retained_events"] = [*raw_ret2, *(("tool_trace", ev) for ev in traces)]
                ctx["finalize_timeout"], self._direct_finalize = s.finalize_stream, True
                try:
                    s.finalize_stream(out)
                finally:
                    self._direct_finalize = False
                if self.progressive and not self.delivery_fsm.wire_committed and any((s.emitted_content, s.emitted_reasoning_or_tool)):
                    self._mark_wire_sent()
                if self.progressive and self._pending_traces and self.delivery_fsm.wire_committed and not out.get("graceful_done"):
                    _ = self._drain_traces(force=True)
                if not out.get("graceful_done"):
                    self.finish(out)
        self._log_turn_summary(out)
    def _log_turn_summary(self, out: dict[str, Any]) -> None:
        s, rc = self.s, out.get("rc")
        self.delivery_fsm, _ = step_delivery(self.delivery_fsm, DeliveryEvent(epoch=self.delivery_fsm.epoch, seq=self._delivery_seq, kind=DeliveryEventKind.DONE if out.get("state") == "done" else DeliveryEventKind.ERROR, channel="", payload=""))
        metrics = TurnSummaryMetrics(b05_skipped_chars=s.b05_skipped_chars, b05_flushed_tail_chars=s.b05_flushed_tail_chars, midstream_replay_blocked=bool(self._post_live_replay_attempted and self.delivery_fsm.wire_committed), post_live_replay_attempted=self._post_live_replay_attempted, client_gone=self.cancelled() or out.get("state") == "client_gone", tool_turn_active=is_present(s.tool_turn), tool_parse_error=bool(s.tool_turn.error) if is_present(s.tool_turn) else False, upstream_rc=rc if type(rc) is int else None, ttft_ms=self._ttft_ms, total_ms=(self.time.monotonic() - self._turn_started_at) * 1000)
        if len(s.hooks) > 1 and callable(s.hooks[1]):
            s.hooks[1](format_turn_summary(self.delivery_fsm, metrics))
    def finish(self, out: dict[str, Any]) -> None:
        s, err, reason, proceed = self.s, self.s.handler._error_body(out, self.s.resilience), "stop", True
        if all(((not is_present(err)), (is_present(s.tool_turn)))):
            s.tool_turn.finish()
            proceed = not self.cancelled() and (s.tool_turn.ok or bool(s.tool_turn.error))
            if s.tool_turn.error:
                err = s.tool_turn.error_body()
            else:
                reason = resolve_tool_turn_finish_reason(has_calls=bool(s.tool_turn.calls), cap_cutoff=bool(getattr(s.tool_turn, "_cap_cutoff", False)))
        if s.ctx.get("defer_explicit_finalize"):
            _ = finalize_deferred_explicit_turn(s.ctx.get("explicit_adapter"), s.ctx.get("explicit_state"), out, tool_turn=s.tool_turn, err=err if is_present(err) and bool(err) else (None if proceed else "aborted"), commit_act=str(s.ctx.get("explicit_commit_act") or "abort") if proceed else "abort", cid_re=s.ctx.get("explicit_cid_re") or s.ctx.get("cid_re"))
        if not is_present(err) and proceed and callable(reg := s.ctx.get("register_post_turn")):
            reg(out)
        if (s.ctx.get("stream_committed") or self.delivery_fsm.wire_committed) and not proceed and not (self.cancelled() or s.disconnected):
            record = TerminalErrorRecord(reason_code=TerminalReasonCode.UPSTREAM_EOF, emission_state=EmissionState.CONTENT if out.get("text") else EmissionState.REASONING if out.get("reasoning") else EmissionState.NONE, commit_state=CommitState.PUBLISHED, req_id=str(s.ctx.get("req_id") or ""))
            _ = s.emit(format_terminal_error_sse(record))
        if proceed:
            self._finish_response(out, err, reason)
    def _finish_response(self, out: dict[str, Any], err: Any, reason: str) -> None:
        s, presend = self.s, all(((is_present(err)), not self.s.ctx["stream_committed"], any((self.s.resilience, self.s.ctx.get("step_job_id")))))
        if presend:
            clean, code, extra = {k: redact_diagnostic_text(v) if isinstance(v, str) else v for k, v in err.items()}, (503 if err.get("type") == "overloaded" else (int(err.get("code") or 502) if any((s.ctx.get("step_job_id"), err.get("type") == CAPACITY_REASON)) else 502)), retry_after_headers(out, err)
            s.handler._send(code, {"error": clean}, extra) if extra else s.handler._send(code, {"error": clean})
            s.handler.close_connection = True
        elif s.commit():
            ok = (self.finish_success(out, reason) if (not is_present(err)) else s.emit(s.error_chunk(err, self.error_usage(out))))
            if any((ok, not s.resilience)):
                _ = s.emit("data: [DONE]\n\n")
    def error_usage(self, out: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return positive_wire_usage(self.s.handler._usage_payload(out.get("usage") or {}, out.get("usage_resolved")))
        except (TypeError, ValueError, AttributeError):
            return None
    def finish_success(self, out: dict[str, Any], reason: str) -> bool:
        s, cid = self.s, str(next(filter(None, (out.get("conversation_id"),)), ""))
        _ = s.flush_compaction_guard() if hasattr(s, "flush_compaction_guard") else True
        ok = s.emit(s.chunk({}, reason, conversation_id=cid))
        if any((ok, not s.resilience)):
            ok, usage = True, s.handler._usage_payload(next(filter(None, (out.get("usage"),)), dict[str, Any]()), out.get("usage_resolved"))
            if usage_chunk_due(usage, out.get("usage_resolved")):
                ok = s.emit(s.chunk({}, reason, usage=usage, conversation_id=cid))
        return ok
def serve_sse_body(handler: Any, ctx: dict[str, Any], hooks: tuple[Any, Any, Any, Any]) -> None:
    _SseBodyRunner(SseStreamSession(handler, ctx, hooks)).run()
