"""Агент-агностичный резидентный пул agy поверх NDJSON stream-json."""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from adapters.agy_reasoning_runner import RunnerConfig, evaluate_sqlite_reasoning_policy
from adapters.stdio_drivers.agy_config import load_agy_resident_config
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_admission import PendingAdmissionTable
from adapters.stdio_drivers.agy_frame_policy import resolve_effective_threshold
from adapters.stdio_drivers.agy_resident_turn import active_standby_count, admit_with_policy, build_turn_span, evaluate_parse_error_retention, finish_turn_span, is_slot_early_stop_latched, log_frame_decision, new_early_stop_latch, record_slot_early_stop_on_retire, wrap_ttft_activity
from adapters.stdio_drivers.agy_pool_delivery import PoolReadContext, maybe_plan_cold_chunking, read_pool_turn
from adapters.stdio_drivers.agy_pool_eligibility import EligibilityDecision, ModelAllowedFn, PoolAction, classify_eligibility, log_pool_decision, log_pool_retire
from adapters.stdio_drivers.agy_pool_reap import PoolLifecycle, ReapTarget, reap_slot
from adapters.stdio_drivers.agy_pool_reasoning import MaxIdxFn, PolicyEvalFn, PoolReasoningLane, ResumeFloor, SlotReasoningState, prepare_warm_turn, snapshot_preexisting_dbs, verify_floor_unchanged
from adapters.stdio_drivers.agy_pool_session import PoolFrame, PoolTurnStream, checkpoint_for, cold_frame, print_timeout_budget_s, turn_fingerprint, warm_frame
from adapters.stdio_drivers.agy_pool_wiring import build_default_pool_runtime, drain_owned_standby
from adapters.stdio_drivers.agy_slot_factory import PressureAdmissionRegistry, SlotCreateRequest, SlotFactoryDeps, StandbyRuntime, create_agy_slot, policy_digest_of
from adapters.stdio_drivers.agy_stream_transport import NdjsonLineBuffer, SubprocessWorkerTransport, TransportFactory, WorkerTransport, is_cancelled
from core.agy_conversation_store import PromptCheckpoint
from core.agy_flag_config import load_agy_turn_policy
from core.agy_resident_chunking import ResidentDeliveryPlan
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeStore, SlotEvent, SlotState, read_free_memory_pct, read_host_total_mb, transition_slot
from core.agy_turn_policy import AgyTurnPolicy
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.stdio_resident.resident_reason_chain import classify_release_retire_reason
from core.turn_phase_span import TurnPhaseSpan, phase_timer
__all__ = ("EligibilityDecision", "NdjsonLineBuffer", "PoolDeps", "ResidentAgyPool", "SubprocessWorkerTransport", "WorkerTransport", "classify_eligibility")
_LOG = logging.getLogger(__name__)
_print_timeout_budget_s = print_timeout_budget_s
@dataclass(frozen=True, slots=True)
class PoolDeps:
    transport_factory: TransportFactory | None = None
    driver: AgyStreamJsonDriver | None = None
    clock: Callable[[], float] = time.monotonic
    free_mem_fn: Callable[[], int] = read_free_memory_pct
    total_mem_fn: Callable[[], int] = read_host_total_mb
    base_env: Mapping[str, str] = field(default_factory=dict)
    source_home: Path | None = None
    is_known_model: ModelAllowedFn | None = None
    reasoning_policy_eval: PolicyEvalFn | None = None
    max_idx_fn: MaxIdxFn | None = None
    runner_config: RunnerConfig | None = None
    policy_fn: Callable[[], AgyTurnPolicy] | None = None
    standby_runtime: StandbyRuntime | None = None
    admission: PressureAdmissionRegistry | None = None

@dataclass(frozen=True, slots=True)
class _PoolTurn:
    ctx: TurnContext
    writer: StreamSink | None
    fingerprint: str
    turn_policy: AgyTurnPolicy
    max_frame_bytes: int

@dataclass(slots=True)
class _Slot:
    key: ResidentAffinityKey
    generation: int
    epoch: int
    state: SlotState
    transport: WorkerTransport
    home_dir: Path
    reasoning_state: SlotReasoningState
    created_at: float
    last_used_at: float
    spawn_print_timeout_s: int
    spawn_cwd: str = ""
    spawn_env_digest: str = ""
    spawn_policy_digest: str = ""
    turns: int = 0
    last_fingerprint: str = ""
    last_checkpoint: PromptCheckpoint | None = None
    spawn_shape_fp: str = ""
    retired: bool = False
    teardown_started: bool = False
    reap_released: bool = False
    emit_lock: threading.Lock = field(default_factory=threading.Lock)
    admission_reservation_id: str | None = None
    standby_hit: bool = False
    standby_slot_id: str | None = None

class ResidentAgyPool(PoolLifecycle[_Slot]):
    """Lazy резидентный пул с резервом до завершения PGID и всех SQLite-ридеров."""
    def __init__(self, launcher_path: str, home_store: ResidentHomeStore, *, policy: PoolPolicy | None = None, deps: PoolDeps | None = None) -> None:
        super().__init__(policy if policy is not None else PoolPolicy())
        self._launcher_path, self._home_store, self._deps = launcher_path, home_store, deps if deps is not None else PoolDeps()
        self._base_env, self._pending_admissions, self._early_stop_latch = dict(self._deps.base_env), PendingAdmissionTable(), new_early_stop_latch()
        self._load_turn_policy = self._deps.policy_fn or (partial(load_agy_turn_policy, env=self._base_env) if self._base_env else AgyTurnPolicy)
        self._driver = self._deps.driver if self._deps.driver is not None else AgyStreamJsonDriver(load_agy_resident_config(self._base_env))
        self._admission, self._standby_runtime, self._owns_standby = build_default_pool_runtime(self._home_store, self._driver, self._source_home, admission=self._deps.admission, standby_runtime=self._deps.standby_runtime, transport_factory=self._deps.transport_factory, clock=self._deps.clock)
        self._policy_eval = self._deps.reasoning_policy_eval or partial(evaluate_sqlite_reasoning_policy, self._base_env)
    def has_unreaped(self) -> bool:
        with self._lock:
            return self._reaping_count > 0
    def _inc_reaping(self) -> None:
        with self._lock:
            self._reaping_count += 1
    def set_enabled(self, enabled: bool) -> int:
        result = super().set_enabled(enabled)
        drain_owned_standby(self._standby_runtime, self._owns_standby and not enabled)
        return result
    def shutdown(self) -> None:
        super().shutdown()
        drain_owned_standby(self._standby_runtime, self._owns_standby)
    def _finish_teardown(self, slot: _Slot) -> bool:
        def on_complete(done: bool) -> None:
            with self._lock:
                retired, release_id, standby_id = slot.retired, None, None
                if done and not slot.reap_released:
                    slot.reap_released, self._reaping_count = True, self._reaping_count - 1
                    release_id, standby_id, slot.standby_slot_id = slot.admission_reservation_id, slot.standby_slot_id, None
                    self._reap_cond.notify_all()
            if release_id:
                try:
                    self._admission.release(release_id)
                except Exception as exc:
                    _LOG.warning("resident_admission_release_failed error=%s", type(exc).__name__)
            if standby_id and self._standby_runtime is not None:
                try:
                    self._standby_runtime.release_claimed(standby_id, success=not retired)
                except Exception as exc:
                    _LOG.warning("resident_standby_release_failed error=%s", type(exc).__name__)
        try:
            target = ReapTarget(slot.transport.pgid, slot.home_dir, slot.emit_lock, slot.transport.terminate_group, readers=(), home_store=self._home_store, reap_timeout_s=self._policy.reap_timeout_s, on_complete=on_complete, readers_fn=lambda: tuple(slot.reasoning_state.active_readers))
            proof = reap_slot(target, ownership_ok=slot.teardown_started and not slot.reap_released)
            if not proof.emit_lock_acquired and not slot.reap_released:
                self.schedule_deferred_reap(slot)
            return proof.can_remove_home
        except Exception as exc:
            _LOG.warning("resident_teardown_error pgid=%s err=%s", slot.transport.pgid, type(exc).__name__)
            return False
    def _source_home(self) -> Path:
        return self._deps.source_home or Path(self._base_env.get("AGY_REAL_HOME") or os.environ.get("AGY_REAL_HOME") or self._base_env.get("HOME") or str(Path.home())).expanduser()
    def _create_slot(self, key: ResidentAffinityKey, ctx: TurnContext, gen: int, fingerprint: str, required_s: int, *, turn_policy: AgyTurnPolicy | None = None, total_mem_mb: int | None = None, free_mem_pct: int | None = None, observed_rss_mb: int = 0, span: TurnPhaseSpan | None = None) -> _Slot | None:
        deps = SlotFactoryDeps(self._home_store, self._driver, self._base_env, self._source_home(), self._deps.transport_factory, self._deps.clock, self._standby_runtime, self._admission, self._launcher_path, self._inc_reaping, pool_policy=self._policy, on_prewrite_ms=(lambda ms: span.record_phase("prewrite_sqlite", ms)) if span is not None else None, snapshot_dbs_fn=snapshot_preexisting_dbs)
        req = SlotCreateRequest(key, ctx, gen, fingerprint, required_s, turn_policy or AgyTurnPolicy(), self._deps.total_mem_fn() if total_mem_mb is None else total_mem_mb, self._deps.free_mem_fn() if free_mem_pct is None else free_mem_pct, observed_rss_mb)
        with phase_timer(self._deps.clock) as _t_sp:
            out = create_agy_slot(deps, req)
        if span is not None:
            span.record_phase("spawn", _t_sp())
        if out is None:
            return None
        with self._lock:
            epoch = self._epoch_seq = self._epoch_seq + 1
        st = transition_slot(transition_slot(SlotState.STARTING, SlotEvent.READY, epoch, epoch)[0], SlotEvent.ACQUIRE, epoch, epoch)[0]
        return _Slot(key, gen, epoch, st, out.transport, out.home_dir, out.reasoning_state, out.created_at, out.created_at, out.spawn_timeout_s, out.spawn_cwd, out.spawn_env_digest, spawn_policy_digest=out.policy_digest, spawn_shape_fp=fingerprint, admission_reservation_id=out.admission_reservation_id, standby_hit=out.standby_hit, standby_slot_id=getattr(out, "claimed_slot_id", None))
    def _admit_new(self, key: ResidentAffinityKey, ctx: TurnContext, next_gen: int, fingerprint: str, required_s: int, *, turn_policy: AgyTurnPolicy | None = None, span: TurnPhaseSpan | None = None) -> _Slot | None:
        slot_key = key.canonical_key()
        def _create() -> _Slot | None:
            with self._lock:
                self._gen_seq = gen = max(self._gen_seq, next_gen)
                rss = sum(s.transport.rss_mb() for s in self._slots.values()) if getattr(getattr(turn_policy, "accel", None), "pressure_admission_enabled", False) else 0
            return self._create_slot(key, ctx, gen, fingerprint, required_s, turn_policy=turn_policy, observed_rss_mb=rss, span=span)
        def _publish(slot: _Slot) -> bool:
            if self._draining or not self._enabled or slot_key in self._slots:
                return False
            self._slots[slot_key] = slot
            return True
        return admit_with_policy(self._pending_admissions, self._lock, slot_key=slot_key, is_admissible=lambda: not self._draining and self._enabled and slot_key not in self._slots, live_counts=lambda: (len(self._slots), active_standby_count(), self._reaping_count), policy=self._policy, total_mem_fn=self._deps.total_mem_fn, free_mem_fn=self._deps.free_mem_fn, create_fn=_create, publish_fn=_publish, on_discard=lambda s: (self._retire(s), self._finish_teardown(s)), base_env=self._base_env, clock=self._deps.clock, span=span)
    def _acquire_slot(self, key: ResidentAffinityKey, turn: _PoolTurn, policy: PoolPolicy, span: TurnPhaseSpan | None = None) -> tuple[_Slot | None, PoolAction, PoolFrame, ResumeFloor | None, ResidentDeliveryPlan | None]:
        ctx, fingerprint, retry = turn.ctx, turn.fingerprint, None
        with self._lock:
            if self._draining or not self._enabled:
                return None, "fallback", PoolFrame("draining" if self._draining else "disabled"), None, None
            required_s = math.ceil(print_timeout_budget_s(ctx, self._driver.config.ttl_s))
            reused, victims, next_gen = self._try_reuse_or_evict(ctx, key.canonical_key(), self._deps.clock())
        for victim in victims:
            self._finish_teardown(victim)
        if next_gen < 0:
            return None, "fallback", PoolFrame("slot_busy"), None, None
        if reused is not None:
            pol_flip = bool(reused.spawn_policy_digest and reused.spawn_policy_digest != policy_digest_of(turn.turn_policy))
            latched = is_slot_early_stop_latched(self._early_stop_latch, key.canonical_key(), reused.epoch, self._base_env)
            ok_shape = not pol_flip and not latched and reused.turns > 0 and fingerprint == reused.spawn_shape_fp
            retry = PoolFrame("policy_changed" if pol_flip else ("early_stop_latched" if latched else "shape_changed")) if not ok_shape else (PoolFrame("print_timeout_insufficient") if reused.spawn_print_timeout_s < required_s else warm_frame(ctx, self._driver, policy, fingerprint, reused.last_fingerprint, reused.last_checkpoint))
            if retry.frame:
                prep = prepare_warm_turn(reused.reasoning_state, reused.epoch, policy_eval=self._policy_eval, max_idx_fn=self._deps.max_idx_fn)
                if prep.allowed:
                    return reused, "hit_reuse", retry, prep.floor, None
                retry = replace(retry, reason=prep.reason, frame=b"")
            if not self._retire(reused):
                return None, "fallback", replace(retry, reason="slot_reap_unconfirmed"), None, None
            next_gen += 1
        cold = cold_frame(ctx, self._driver, policy, admission_enabled=turn.turn_policy.accel.frame_admission_enabled)
        plan = maybe_plan_cold_chunking(ctx, self._driver, policy, turn.turn_policy) if retry is None and cold.reason == "frame_oversize" else None
        if not cold.frame and plan is None:
            if cold.reason == "frame_oversize" and retry is not None and retry.reason == "prompt_rewritten":
                _LOG.info("resident_frame_reason_chain primary=%s secondary=%s", cold.reason, [retry.reason])
            return None, "fallback", retry if retry is not None and retry.reason == "delta_frame_oversize" else cold, None, None
        slot = self._admit_new(key, ctx, next_gen, fingerprint, required_s, turn_policy=turn.turn_policy, span=span)
        if slot is None:
            return None, "fallback", replace(cold, reason="slot_unavailable", frame=b""), None, None
        if retry is not None:
            if retry.reason == "delta_frame_oversize":
                log_frame_decision(retry, "fallback", policy, turn.turn_policy, _LOG)
            return slot, "retire_respawn", replace(cold, reason=retry.reason, delta_len=retry.delta_len), None, None
        return slot, "hit_cold", cold, None, plan
    def _release(self, slot: _Slot, epoch: int, fingerprint: str, checkpoint: PromptCheckpoint | None) -> tuple[bool, bool, str]:
        with self._lock:
            if not self._owns_slot(slot, epoch):
                return False, False, "not_owned"
            if self._enabled and not self._draining and checkpoint is not None:
                slot.last_fingerprint, slot.last_checkpoint, slot.turns, slot.last_used_at = fingerprint, checkpoint, slot.turns + 1, self._deps.clock()
                slot.state, _ = transition_slot(slot.state, SlotEvent.TURN_DONE, epoch, epoch)
                return True, False, ""
            return True, self._claim_teardown(slot), "draining" if self._draining else ("disabled" if not self._enabled else "no_checkpoint")
    def _sqlite_enabled(self) -> bool:
        policy = self._policy_eval()
        return bool(getattr(policy, "enabled", getattr(policy, "allowed", policy is True)))
    def _attach_lane(self, stream: PoolTurnStream, slot: _Slot, epoch: int, warm_floor: ResumeFloor | None) -> PoolReasoningLane | None:
        if warm_floor is None and not self._sqlite_enabled():
            return None
        lane = PoolReasoningLane(slot.reasoning_state, epoch=epoch, on_emit=stream.emit_sqlite_reasoning, policy_eval=self._policy_eval, max_idx_fn=self._deps.max_idx_fn, runner_config=self._deps.runner_config, warm_floor=warm_floor)
        stream.attach_reasoning_lane(lane)
        return lane
    def _execute_on_slot(self, slot: _Slot, turn: _PoolTurn, payload: bytes | ResidentDeliveryPlan, warm_floor: ResumeFloor | None, lane_enabled: bool, span: TurnPhaseSpan | None = None) -> TurnResult:
        ctx, fingerprint, epoch, stream, owns_slot = turn.ctx, turn.fingerprint, slot.epoch, None, partial(self._owns_slot, slot, slot.epoch)
        try:
            if span is not None:
                ctx = wrap_ttft_activity(ctx, span, self._deps.clock)
            standby_hit, slot.standby_hit = slot.standby_hit, False
            stream = PoolTurnStream(ctx, turn.writer, slot.emit_lock, owns_slot, turn_policy=turn.turn_policy, standby_hit=standby_hit)
            lane = self._attach_lane(stream, slot, epoch, warm_floor) if lane_enabled else None
            if lane is not None and warm_floor is not None:
                with slot.emit_lock:
                    owned = owns_slot()
                    armed = owned and lane.start_warm()
                if not armed:
                    _ = owned and self._retire(slot)
                    return stream.fail("warm_reasoning_arm_failed" if owned else "aborted_or_evicted")
            read = PoolReadContext(ctx, slot.transport, epoch, owns_slot, self._deps.clock, self._policy.turn_idle_s, None if warm_floor is None else partial(verify_floor_unchanged, slot.reasoning_state, warm_floor, max_idx_fn=self._deps.max_idx_fn), print_timeout_budget_s, max_frame_bytes=turn.max_frame_bytes)
            result, clean_ok = read_pool_turn(stream, self._driver, payload, read, lane)
            if not clean_ok or (lane is not None and lane.retire_required):
                ret = evaluate_parse_error_retention(result=result, is_alive=bool(getattr(slot.transport, "is_alive", lambda: False)()), owns_slot=owns_slot(), lane_poisoned=bool(lane is not None and lane.retire_required), clean_boundary=bool(clean_ok), base_env=self._base_env)
                if lane is None or not lane.retire_required:
                    log_pool_retire(ret.reason, "execute")
                record_slot_early_stop_on_retire(self._early_stop_latch, slot.key.canonical_key(), epoch, result, self._base_env, _LOG)
                self._retire(slot)
                return result
            checkpoint = checkpoint_for(ctx, fingerprint, result)
        except BaseException as exc:
            self._retire(slot)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if any(c.__name__ == "LiveParserError" for c in type(exc).__mro__):
                from dataclasses import replace as _replace
                kind, err = str(getattr(exc, "error_kind", "") or ""), str(exc)[:500] or "live_parser_error"
                log_pool_retire("turn_not_clean", "execute")
                _LOG.info("resident_live_parser_error error_kind=%s", kind)
                return _replace(stream.fail(err, error_kind=kind), state="live_invalidated") if stream is not None else TurnResult(state="live_invalidated", rc=1, err=err, error_kind=kind)
            log_pool_retire("exception", "execute", exc=exc)
            return stream.fail(str(exc) or type(exc).__name__) if stream is not None else TurnResult(state="error", rc=1, err=str(exc) or type(exc).__name__)
        owned, should_retire, retire_cause = self._release(slot, epoch, fingerprint, checkpoint)
        if not owned:
            return stream.fail("aborted_or_evicted")
        if should_retire:
            log_pool_retire("release_retire", "release")
            self._finish_teardown(slot)
            rc_chain = classify_release_retire_reason(has_checkpoint=checkpoint is not None, text=result.text, reasoning=result.reasoning, tool_calls_count=len(result.tool_calls or ()), fallback_reason=retire_cause)
            _LOG.info("resident_retire_reason primary=%s secondary=%s", rc_chain.primary, list(rc_chain.secondary))
        return result
    def execute_if_eligible(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult | None:
        turn_policy, effective_policy, valid = self._load_turn_policy(), self._policy, True
        if turn_policy.resident_frame_clamp_enabled:
            threshold, valid, _ = resolve_effective_threshold(turn_policy.frame_clamp_bytes, policy_valid=turn_policy.frame_policy_valid, base_limit=self._policy.frame_clamp_bytes)
            effective_policy = replace(self._policy, frame_clamp_bytes=threshold) if valid else self._policy
        dec = classify_eligibility(ctx, self._driver, effective_policy, check_frame=False)
        action: PoolAction = "fallback"
        frame = PoolFrame(dec.reason)
        span = build_turn_span(ctx, action, self._base_env, self._deps.clock)
        res: TurnResult | None = None
        try:
            if not valid:
                frame = PoolFrame("invalid_frame_policy")
            elif self._draining or not self._enabled:
                frame = PoolFrame("draining" if self._draining else "disabled")
            elif dec.key is not None:
                if is_cancelled(ctx):
                    frame = PoolFrame("cancelled")
                    return (res := TurnResult(state="error", rc=1, err="cancelled"))
                turn = _PoolTurn(ctx, sse_writer, turn_fingerprint(ctx), turn_policy, min(effective_policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES))
                slot, action, frame, floor, plan = self._acquire_slot(dec.key, turn, effective_policy, span=span)
                if slot is not None:
                    return (res := self._execute_on_slot(slot, turn, plan if plan is not None else frame.frame, warm_floor=floor, lane_enabled=action != "hit_reuse" or floor is not None, span=span))
            return None
        finally:
            finish_turn_span(span, res, action, frame.reason, self._deps.clock)
            log_pool_decision(ctx, dec.affinity_src, action, frame.reason, delta_len=frame.delta_len, frame_bytes=frame.encoded_frame_bytes if frame.encoded_frame_bytes is not None else len(frame.frame), is_known_model=self._deps.is_known_model)
            log_frame_decision(frame, action, effective_policy if valid else None, turn_policy, _LOG)
