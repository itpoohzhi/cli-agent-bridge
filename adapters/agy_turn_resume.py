from __future__ import annotations
import hashlib
import threading
import time
import uuid
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, is_dataclass, replace
from subprocess import Popen, TimeoutExpired
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable, TypedDict, Unpack, cast
from adapters import agy_cid_binding, agy_resume_decision_log as dlog, agy_resume_lifecycle
from adapters.agy_resume_config_io import agy_resume_config_sha256, sync_resume_config_digests
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard, ResumeStreamTainted
from core import agy_resume_plan as plan
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.agy_resume_policy import V2LeaseContext, agy_resume_enabled, agy_resume_v2_enabled, map_v2_settle_outcome, resolve_v2_lease_failure, resolve_v2_prepare_conflict, resolve_v2_stream_abort
from core.backend_adapter import BackendUnavailable, TurnContext, TurnResult
from core.operation_ledger_v2 import OperationLedgerV2, check_v2_pre_dispatch
from core.terminal_outcome_v2 import LedgerBlockedError, OperationPhase, ResumeV2ConflictError, TerminalOutcomeCode, resolve_outcome
if TYPE_CHECKING:
    from pathlib import Path
    from adapters.agy_config import AgyConfigSnapshot
    from core import agy_clean_home, agy_tool_guard_flags, lossless_turn_delivery
_ResumeOptions = TypedDict("_ResumeOptions", {"enabled": Callable[[], bool], "exit_grace_s": float, "v2_enabled": Callable[[], bool], "ledger_v2": OperationLedgerV2 | None, "owns_flag_store": bool}, total=False)
_always_false: Callable[[], bool] = bool
def _reject_reason(result: TurnResult, guard: ResumeLineGuard) -> str: return "turn_failed" if result.rc != 0 or bool(result.err) or result.state != "done" else ("guard_rejected" if not guard.ended_on_result or not guard.cid or guard.tainted else "")
def _res_failed(res: TurnResult, guard: ResumeLineGuard, has_target: bool) -> bool: return bool(_reject_reason(res, guard)) if bool(getattr(guard, "_enabled", has_target)) else (res.rc != 0 or bool(res.err) or res.state != "done")
@dataclass(frozen=True, slots=True)
class ResumeRequest:
    ctx: TurnContext
    prompt: str
    cwd: str
    is_zero_canon: bool
    operation_id: str = ""
    attempt_index: int = 1
    def attempt(self, reason: str, target: CommitTarget | None, cid: str = "", delta: str = "") -> ResumeAttempt:
        ctx = replace(self.ctx, conversation_id=cid) if is_dataclass(self.ctx) and not isinstance(self.ctx, type) else cast("TurnContext", cast("object", SimpleNamespace(**{**vars(self.ctx), "conversation_id": cid})))
        return ResumeAttempt(ctx, delta if cid else self.prompt, bool(cid), ResumeLineGuard(cid, enabled=target is not None), target, reason, ctx.model, len(self.prompt))
@dataclass(frozen=True, slots=True)
class AgyLaunch:
    snap: AgyConfigSnapshot
    plan: lossless_turn_delivery.TurnFramePlan
    iso: agy_clean_home.AgyTurnIsolation
    cwd: str | Path | None
@dataclass(frozen=True, slots=True)
class CommitTarget:
    store: AgyConversationStore
    key: tuple[str, str]
    fingerprint: str
    prompt: str
    expected_epoch: int
    prev_input_tokens: int
    is_resume: bool
    enabled: Callable[[], bool]
    exit_grace_s: float
    v2_ctx: V2LeaseContext | None = None
    ledger_v2: OperationLedgerV2 | None = None
    def commit(self, proc: Popen[bytes], record: ConversationRecord) -> str:
        try:
            if proc.wait(timeout=self.exit_grace_s) != 0:
                return "exit_nonzero"
        except TimeoutExpired:
            return "exit_timeout"
        if (v2 := self.v2_ctx) is None:
            return "" if self.store.commit(self.key, record, expected_epoch=self.expected_epoch, is_enabled=self.enabled) else ("epoch_stale" if self.enabled() else "flag_off_inflight")
        if not self.enabled():
            return "flag_off_inflight"
        ok, err = self.store.ack_v2(v2.key, record, expected_version=v2.version, lease_token=v2.lease_token, expected_v2_epoch=v2.v2_epoch)
        self._mark_v2_term(TerminalOutcomeCode.COMPLETED if ok else TerminalOutcomeCode.RESUME_CONFLICT)
        return "" if ok else (err or "resume_conflict")
    def _mark_v2_term(self, code: TerminalOutcomeCode) -> None:
        if self.ledger_v2 is not None and self.v2_ctx is not None and self.v2_ctx.operation_id:
            self.ledger_v2.mark_terminal(self.v2_ctx.operation_id, code)
@dataclass(slots=True)
class ResumeAttempt:
    ctx: TurnContext
    prompt: str
    is_resume: bool
    guard: ResumeLineGuard
    _target: CommitTarget | None
    _reason: str
    _model: str
    _full_prompt_len: int
    _is_replay: bool = False
    anchor_idx: int | None = None
    reasoning_emitted: bool = False
    _meta: dlog.DecisionLogMeta = dlog.EMPTY_DECISION_META
    _settled: bool = False
    def mark_emitted(self) -> None: self.reasoning_emitted = True
    def note_post_ack_anchor(self, anchor_idx: int) -> None: self.anchor_idx = anchor_idx if self.anchor_idx is None else max(self.anchor_idx, anchor_idx)
    def with_meta(self, meta: dlog.DecisionLogMeta) -> ResumeAttempt:
        self._meta = meta
        return self
    def settle(self, process: Popen[bytes], result: TurnResult) -> TurnResult:
        self._settled = True
        if target := self._target:
            reason, v2 = self._commit(target, process, result), target.v2_ctx
            if v2 is not None and reason and reason != "resume_conflict":
                target._mark_v2_term(map_v2_settle_outcome(reason))
            dlog.log_attempt_decision(self, "skip" if reason else "commit", reason or "committed", self.guard.cid)
            if v2 is not None and reason == "resume_conflict":
                raise ResumeV2ConflictError(resolve_outcome(TerminalOutcomeCode.RESUME_CONFLICT, operation_id=v2.operation_id, detail=reason))
        return result
    def _commit(self, dst: CommitTarget, proc: Popen[bytes], result: TurnResult) -> str:
        if (reason := _reject_reason(result, self.guard)) or not (echo := plan.build_echo(result.text, tool_calls=result.tool_calls)):
            return reason or "empty_echo"
        if dst.is_resume and result.usage.input_tokens < dst.prev_input_tokens:
            return "context_shrunk"
        return dst.commit(proc, ConversationRecord(self.guard.cid, checkpoint, result.usage.input_tokens)) if (checkpoint := plan.make_checkpoint(dst.prompt, dst.fingerprint, echo)).digest and checkpoint.echo else "checkpoint_failed"
class AgyTurnResume:
    def __init__(self, store: AgyConversationStore | None = None, *, anchor_provider: Callable[[str], int | None] | None = None, flag_store: agy_tool_guard_flags.AgyFlagSnapshotStore | None = None, **options: Unpack[_ResumeOptions]) -> None:
        self._store, self._enabled = (store if store is not None else AgyConversationStore()), options.get("enabled", agy_resume_enabled)
        self._v2_enabled, self._ledger_v2, self._exit_grace_s = options.get("v2_enabled", _always_false if "enabled" in options else agy_resume_v2_enabled), options.get("ledger_v2"), float(options.get("exit_grace_s", 2.0))
        self._flag_store, self._owns_flag_store, self._anchor_provider = flag_store, options.get("owns_flag_store", False), anchor_provider
        self._config_sha, self._config_v2, self._lifecycle, self._lock, self._v2_was_on = cast(str | None, None), cast(str | None, None), agy_resume_lifecycle.ResumeLifecycleGate(), threading.Lock(), False
    def run(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        with self._lock:
            v2_on = self._v2_enabled()
            if not v2_on and (self._v2_was_on or self._store.size_v2() > 0):
                self._store.clear_v2()
            self._v2_was_on = v2_on
        return self._run_guarded(request, execute, v2=v2_on) if v2_on or self._ledger_for(request) is not None else self._run_legacy(request, execute)
    def _run_legacy(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        if not (attempt := self._prepare(request)).is_resume or (target := attempt._target) is None:
            return execute(attempt)
        try:
            with self._anchor_scope(attempt):
                return execute(attempt)
        except (ResumeCidMismatch, BrokenPipeError) as exc:
            if self._lifecycle.is_closed() or self._lifecycle.is_draining():
                raise BackendUnavailable("agy_draining_or_overloaded") from exc
            if attempt.reasoning_emitted or getattr(attempt.guard, "emitted", False):
                raise ResumeStreamTainted("agy_resume_stream_tainted") from exc
            replay = request.attempt("cid_mismatch" if isinstance(exc, ResumeCidMismatch) else "broken_pipe", replace(target, prev_input_tokens=0, is_resume=False)).with_meta(attempt._meta)
        replay._is_replay = True
        dlog.log_attempt_decision(replay, "fallback", replay._reason)
        return execute(replay)
    def _op_id(self, req: ResumeRequest) -> str: return req.operation_id or str(getattr(req.ctx, "operation_id", "") or "")
    def _ledger_for(self, req: ResumeRequest) -> OperationLedgerV2 | None: return self._ledger_v2 if not req.is_zero_canon and self._ledger_v2 is not None and self._ledger_v2.is_enabled() else None
    def _anchor_scope(self, attempt: ResumeAttempt) -> AbstractContextManager[object]: return agy_cid_binding.resume_anchor_scope(attempt.ctx, self._anchor_provider, attempt.note_post_ack_anchor) if attempt.is_resume else nullcontext()
    def _check_ledger(self, ledger: OperationLedgerV2 | None, op_id: str, digest: str, request: ResumeRequest) -> OperationLedgerV2 | None: return None if ledger is None or check_v2_pre_dispatch(ledger, op_id, digest, attempt_index=request.attempt_index).reason == "disabled" else ledger
    def _live_operation(self, ledger: OperationLedgerV2 | None, op_id: str) -> bool:
        if ledger is not None and not op_id:
            raise LedgerBlockedError(resolve_outcome(TerminalOutcomeCode.RESUME_CONFLICT, detail="missing_operation_id"), submit_count=0)
        return ledger is not None and (rec := ledger.get_record(op_id)) is not None and (rec.phase not in (OperationPhase.TERMINAL, OperationPhase.QUEUED) or rec.expires_ts > time.time())
    def _prepare_reserved(self, request: ResumeRequest, op_id: str, ledger: OperationLedgerV2 | None, v2: bool) -> ResumeAttempt:
        try:
            return self._prepare(request, v2=v2)
        except BaseException as exc:
            if ledger is not None and isinstance(exc, ResumeV2ConflictError):
                ledger.mark_terminal(op_id, TerminalOutcomeCode.RESUME_CONFLICT)
            elif ledger is not None:
                ledger.mark_submission_unknown(op_id)
            raise
    def _run_guarded(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult], *, v2: bool) -> TurnResult:
        ledger, op_id, res, digest = self._ledger_for(request), self._op_id(request), None, hashlib.sha256(request.prompt.encode("utf-8")).hexdigest()
        attempt = None if self._live_operation(ledger, op_id) else self._prepare(request, v2=v2)
        ledger, attempt = (active := self._check_ledger(ledger, op_id, digest, request)), attempt or self._prepare_reserved(request, op_id, active, v2)
        try:
            self._lease_and_dispatch(attempt, op_id, ledger, digest)
            with self._anchor_scope(attempt):
                return (res := execute(attempt))
        except ResumeV2ConflictError:
            raise
        except BaseException as exc:
            if ledger is not None:
                ledger.mark_submission_unknown(op_id)
            if isinstance(exc, (ResumeCidMismatch, BrokenPipeError)):
                raise resolve_v2_stream_abort(op_id, type(exc).__name__) from exc
            raise
        finally:
            self._finish(attempt, res, op_id, ledger)
    def _lease_and_dispatch(self, attempt: ResumeAttempt, op_id: str, ledger: OperationLedgerV2 | None, digest: str) -> None:
        if (target := attempt._target) is not None and (ctx := target.v2_ctx) is not None:
            attempt._target = target = replace(target, ledger_v2=ledger)
            if attempt.is_resume and self._store.lease_v2(ctx.key, ctx.version, ctx.lease_token, expected_v2_epoch=ctx.v2_epoch) is None:
                target._mark_v2_term(TerminalOutcomeCode.RESUME_CONFLICT)
                raise resolve_v2_lease_failure(op_id)
        if ledger is not None and not ledger.mark_dispatched(op_id, expected_digest=digest):
            raise resolve_v2_stream_abort(op_id, "dispatch_cas_failed")
    def _finish(self, attempt: ResumeAttempt, res: TurnResult | None, op_id: str, ledger: OperationLedgerV2 | None) -> None:
        ctx = attempt._target.v2_ctx if attempt._target is not None else None
        if ctx is not None and ctx.lease_token:
            self._store.release_v2(ctx.key, ctx.lease_token)
        if res is None or ledger is None or (ctx is not None and attempt._settled):
            return
        if _res_failed(res, attempt.guard, attempt._target is not None):
            ledger.mark_terminal(op_id, TerminalOutcomeCode.TURN_FAILED)
        elif ctx is not None:
            ledger.mark_submission_unknown(op_id)
        else:
            ledger.mark_terminal(op_id, TerminalOutcomeCode.COMPLETED)
    def run_spawn(self, spawn: Callable[[], Popen[bytes]], register: Callable[[int], None], *, is_replay: bool = False) -> Popen[bytes]: return self._lifecycle.run_spawn(spawn, register, is_replay=is_replay)
    def _clear_all(self) -> None:
        self._store.clear()
        self._store.clear_v2()
    def _end(self, fn: Callable[[Callable[[], None]], object]) -> None:
        fn(self._clear_all)
        if self._owns_flag_store and self._flag_store is not None:
            self._flag_store.stop()
    def begin_drain(self) -> None: self._end(self._lifecycle.begin_drain)
    def close(self) -> None: self._end(self._lifecycle.close)
    def _sync_enabled(self) -> tuple[bool, bool]:
        if not (on := self._enabled()):
            self._store.clear()
        return on, on and self._enabled is agy_resume_enabled and self._sync_config(False)
    def _sync_config(self, v2: bool) -> bool:
        with self._lock:
            changed, self._config_sha, self._config_v2 = sync_resume_config_digests(self._config_sha, self._config_v2, agy_resume_config_sha256)
            if changed:
                self._clear_all()
                dlog.log_resume_decision("clear_v2" if v2 else "clear", "config_changed")
            return changed
    def _prep_reason(self, request: ResumeRequest, v2: bool) -> str:
        if v2 and self._v2_enabled is agy_resume_v2_enabled:
            self._sync_config(True)
        return "zero_canon" if request.is_zero_canon else "flag_off" if not v2 and not self._sync_enabled()[0] else "images_present" if request.ctx.images else "" if request.ctx.emulate_tools else "tools_not_emulated"
    def _prepare(self, request: ResumeRequest, *, v2: bool = False) -> ResumeAttempt:
        start, attempt = (t0 := time.perf_counter()), request.attempt(reason, None) if (reason := self._prep_reason(request, v2)) else self._try_resume(request, t0, v2=v2)
        attempt._meta = dlog.DecisionLogMeta(prepare_ms=dlog.elapsed_ms(start)) if attempt._meta is dlog.EMPTY_DECISION_META else attempt._meta
        self._log_start(attempt, attempt._target.key if attempt._target else None)
        return attempt
    def _log_start(self, attempt: ResumeAttempt, key: tuple[str, str] | None) -> None:
        if attempt._reason != "flag_off" and (attempt._reason != "zero_canon" or self._enabled()):
            dlog.log_attempt_decision(attempt, "resume" if attempt.is_resume else ("bypass" if key is None else "replay"), attempt._reason, attempt.ctx.conversation_id)
    def _shape_key(self, req: ResumeRequest) -> tuple[str, str] | None:
        ctx, scoped = req.ctx, getattr(identity := getattr(req.ctx, "resident_identity", None), "scoped_session_id", "")
        return None if getattr(ctx, "conversation_ephemeral", True) or getattr(identity, "ephemeral", True) or not (isinstance(scoped, str) and scoped) else (scoped, plan.shape_fingerprint(plan.TurnShape(ctx.model, ctx.effort, req.cwd, ctx.emulate_tools, (ctx.tool_schemas, getattr(ctx, "tool_choice", None)))))
    def _target_entry(self, req: ResumeRequest, key: tuple[str, str], v2: bool) -> tuple[CommitTarget, tuple[ConversationRecord | None, int] | None]:
        epoch, (rec, ver, ep) = (0 if v2 else self._store.epoch), (self._store.peek_v2_snapshot(key) if v2 else (self._store.peek(key), 0, 0))
        return CommitTarget(self._store, key, key[1], req.prompt, epoch, 0, False, self._v2_enabled if v2 else self._enabled, self._exit_grace_s, V2LeaseContext(key, ver, "", self._op_id(req), v2_epoch=ep) if v2 else None), (rec, ver) if rec is not None or not v2 else None
    def _try_resume(self, req: ResumeRequest, start: float, *, v2: bool = False) -> ResumeAttempt:
        if (key := self._shape_key(req)) is None:
            return req.attempt("no_identity", None)
        target, entry = self._target_entry(req, key, v2)
        if entry is None or (record := entry[0]) is None:
            return req.attempt("no_record", target)
        ts, decision = time.perf_counter(), plan.select_delta(req.prompt, key[1], record.checkpoint, policy=dlog.build_echo_policy(self._flag_store.current(), req.ctx.tool_schemas) if self._flag_store else None)
        meta, lease = dlog.make_decision_meta(decision, start, dlog.elapsed_ms(ts), req.prompt, record.checkpoint.length), target.v2_ctx
        if decision.reason != "resumed":
            if lease is not None:
                resolve_v2_prepare_conflict(decision.reason, has_acked=True, operation_id=lease.operation_id)
                raise resolve_v2_lease_failure(lease.operation_id, decision.reason)
            return req.attempt(decision.reason, target).with_meta(meta)
        if (epoch := 0 if lease is not None else self._store.claim(key, record)) is None:
            return req.attempt("claim_lost", target)
        return req.attempt(decision.reason, replace(target, expected_epoch=epoch, prev_input_tokens=record.input_tokens, is_resume=True, v2_ctx=V2LeaseContext(key, entry[1], uuid.uuid4().hex, lease.operation_id, v2_epoch=lease.v2_epoch) if lease is not None else None), record.cid, decision.delta).with_meta(meta)
