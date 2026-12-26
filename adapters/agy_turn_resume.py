from __future__ import annotations
import hashlib
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, is_dataclass, replace
from subprocess import Popen, TimeoutExpired
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypedDict, Unpack, cast, final
from adapters import agy_resume_decision_log as dlog
from adapters.agy_cid_binding import resume_anchor_scope
from adapters.agy_resume_config_io import agy_resume_config_sha256, sync_resume_config_digests
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard, ResumeStreamTainted
from adapters.agy_resume_lifecycle import ResumeLifecycleGate
from core import agy_resume_plan as plan
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.agy_resume_policy import V2LeaseContext, agy_resume_enabled, agy_resume_v2_enabled, map_v2_settle_outcome, resolve_v2_lease_failure, resolve_v2_prepare_conflict, resolve_v2_stream_abort
from core.backend_adapter import BackendUnavailable, TurnContext, TurnResult
from core.operation_ledger_v2 import OperationLedgerV2, check_v2_pre_dispatch
from core.terminal_outcome_v2 import ResumeV2ConflictError, TerminalOutcomeCode, resolve_outcome
if TYPE_CHECKING:
    from pathlib import Path
    from adapters.agy_config import AgyConfigSnapshot
    from core import agy_clean_home, agy_tool_guard_flags, lossless_turn_delivery
_ResumeOptions = TypedDict("_ResumeOptions", {"enabled": Callable[[], bool], "exit_grace_s": float, "v2_enabled": Callable[[], bool], "ledger_v2": OperationLedgerV2 | None}, total=False)
def _always_false() -> bool:
    return False
def _reject_reason(result: TurnResult, guard: ResumeLineGuard) -> str:
    return "turn_failed" if result.rc != 0 or bool(result.err) or result.state != "done" else ("guard_rejected" if not guard.ended_on_result or not guard.cid or guard.tainted else "")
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
        ok, err = self.store.ack_v2(v2.key, record, expected_version=v2.version, lease_token=v2.lease_token)
        self._mark_v2_term(TerminalOutcomeCode.COMPLETED if ok else TerminalOutcomeCode.RESUME_CONFLICT)
        return "" if ok else (err or "resume_conflict")
    def _mark_v2_term(self, code: TerminalOutcomeCode) -> None:
        if self.ledger_v2 is not None and self.v2_ctx is not None and self.v2_ctx.operation_id:
            self.ledger_v2.mark_terminal(self.v2_ctx.operation_id, code)
@final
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
    def mark_emitted(self) -> None:
        self.reasoning_emitted = True
    def note_post_ack_anchor(self, anchor_idx: int) -> None:
        self.anchor_idx = anchor_idx if self.anchor_idx is None else max(self.anchor_idx, anchor_idx)
    def with_meta(self, meta: dlog.DecisionLogMeta) -> ResumeAttempt:
        self._meta = meta
        return self
    def settle(self, process: Popen[bytes], result: TurnResult) -> TurnResult:
        if target := self._target:
            reason, v2 = self._commit(target, process, result), target.v2_ctx
            if v2 is not None and reason and reason != "resume_conflict":
                if v2.lease_token:
                    target.store.release_v2(v2.key, v2.lease_token)
                target._mark_v2_term(map_v2_settle_outcome(reason))
            dlog.log_attempt_decision(self, "skip" if reason else "commit", reason or "committed", self.guard.cid)
            if v2 is not None and reason == "resume_conflict":
                raise ResumeV2ConflictError(resolve_outcome(TerminalOutcomeCode.RESUME_CONFLICT, operation_id=v2.operation_id, detail=reason))
        return result
    def _commit(self, dst: CommitTarget, proc: Popen[bytes], result: TurnResult) -> str:
        if reason := _reject_reason(result, self.guard):
            return reason
        if not (echo := plan.build_echo(result.text, tool_calls=result.tool_calls)):
            return "empty_echo"
        tokens = result.usage.input_tokens
        if dst.is_resume and tokens < dst.prev_input_tokens:
            return "context_shrunk"
        checkpoint = plan.make_checkpoint(dst.prompt, dst.fingerprint, echo)
        return dst.commit(proc, ConversationRecord(self.guard.cid, checkpoint, tokens)) if checkpoint.digest and checkpoint.echo else "checkpoint_failed"
@final
class AgyTurnResume:
    def __init__(self, store: AgyConversationStore | None = None, *, anchor_provider: Callable[[str], int | None] | None = None, flag_store: agy_tool_guard_flags.AgyFlagSnapshotStore | None = None, owns_flag_store: bool = False, **options: Unpack[_ResumeOptions]) -> None:
        self._store, self._enabled = (store if store is not None else AgyConversationStore()), options.get("enabled", agy_resume_enabled)
        default_v2 = agy_resume_v2_enabled if self._enabled is agy_resume_enabled else _always_false
        self._v2_enabled = options.get("v2_enabled", default_v2)
        self._ledger_v2, self._exit_grace_s = options.get("ledger_v2"), float(options.get("exit_grace_s", 2.0))
        self._flag_store, self._owns_flag_store, self._anchor_provider = flag_store, owns_flag_store, anchor_provider
        self._config_sha = self._config_v2 = cast(str | None, None)
        self._lifecycle, self._lock = ResumeLifecycleGate(), threading.Lock()
    def run(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        return self._run_v2(request, execute) if self._v2_enabled() else self._run_legacy(request, execute)
    def _run_legacy(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        if not (attempt := self._prepare(request)).is_resume or (target := attempt._target) is None:
            return execute(attempt)
        try:
            with resume_anchor_scope(attempt.ctx, self._anchor_provider, attempt.note_post_ack_anchor):
                return execute(attempt)
        except (ResumeCidMismatch, BrokenPipeError) as exc:
            if self._lifecycle.is_closed() or self._lifecycle.is_draining():
                raise BackendUnavailable("agy_draining_or_overloaded") from exc
            if attempt.reasoning_emitted or getattr(attempt.guard, "emitted", False):
                raise ResumeStreamTainted("agy_resume_stream_tainted") from exc
            reason = "cid_mismatch" if isinstance(exc, ResumeCidMismatch) else "broken_pipe"
        replay = request.attempt(reason, replace(target, prev_input_tokens=0, is_resume=False)).with_meta(attempt._meta)
        replay._is_replay = True
        dlog.log_attempt_decision(replay, "fallback", reason)
        return execute(replay)
    def _reserve_v2(self, request: ResumeRequest, attempt: ResumeAttempt) -> str:
        v2 = target.v2_ctx if (target := attempt._target) is not None else None
        op_id = v2.operation_id if v2 is not None else ""
        if op_id and self._ledger_v2 is not None:
            check_v2_pre_dispatch(self._ledger_v2, op_id, hashlib.sha256(request.prompt.encode("utf-8")).hexdigest(), attempt_index=request.attempt_index)
        if attempt.is_resume and target is not None and v2 is not None:
            if self._store.lease_v2(v2.key, v2.version, v2.lease_token) is None:
                target._mark_v2_term(TerminalOutcomeCode.RESUME_CONFLICT)
                raise resolve_v2_lease_failure(op_id)
        return op_id
    def _run_v2(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        op_id = self._reserve_v2(request, attempt := self._prepare(request, v2=True))
        try:
            if op_id and self._ledger_v2 is not None:
                self._ledger_v2.mark_dispatched(op_id)
            if not attempt.is_resume:
                return execute(attempt)
            with resume_anchor_scope(attempt.ctx, self._anchor_provider, attempt.note_post_ack_anchor):
                return execute(attempt)
        except ResumeV2ConflictError:
            self._abort_v2(attempt._target, "")
            raise
        except (ResumeCidMismatch, BrokenPipeError) as exc:
            self._abort_v2(attempt._target, op_id)
            raise resolve_v2_stream_abort(op_id, type(exc).__name__) from exc
        except BaseException:
            self._abort_v2(attempt._target, op_id)
            raise
    def _abort_v2(self, target: CommitTarget | None, op_id: str) -> None:
        if target is not None and (v2 := target.v2_ctx) is not None and v2.lease_token:
            self._store.release_v2(v2.key, v2.lease_token)
        if op_id and self._ledger_v2 is not None:
            self._ledger_v2.mark_submission_unknown(op_id)
    def run_spawn(self, spawn: Callable[[], Popen[bytes]], register: Callable[[int], None], *, is_replay: bool = False) -> Popen[bytes]:
        return self._lifecycle.run_spawn(spawn, register, is_replay=is_replay)
    def _log_start(self, attempt: ResumeAttempt, key: tuple[str, str] | None, *, v2: bool = False) -> None:
        if attempt._reason != "flag_off" and (attempt._reason != "zero_canon" or v2 or self._enabled()):
            dlog.log_attempt_decision(attempt, "resume" if attempt.is_resume else ("bypass" if key is None else "replay"), attempt._reason, attempt.ctx.conversation_id)
    def _stop_flags(self) -> None:
        if self._owns_flag_store and self._flag_store is not None:
            self._flag_store.stop()
    def begin_drain(self) -> None:
        self._lifecycle.begin_drain(self._store.clear)
        self._stop_flags()
    def close(self) -> None:
        self._lifecycle.close(self._store.clear)
        self._stop_flags()
    def _sync_enabled(self) -> tuple[bool, bool]:
        if not (is_on := self._enabled()):
            self._store.clear()
        if not is_on or self._enabled is not agy_resume_enabled:
            return is_on, False
        with self._lock:
            changed, self._config_sha, self._config_v2 = sync_resume_config_digests(self._config_sha, self._config_v2, agy_resume_config_sha256)
            if changed:
                self._store.clear()
        if changed:
            dlog.log_resume_decision("clear", "config_changed")
        return is_on, changed
    def _prepare(self, request: ResumeRequest, *, v2: bool = False) -> ResumeAttempt:
        start = time.perf_counter()
        reason = "zero_canon" if request.is_zero_canon else "flag_off" if not v2 and not self._sync_enabled()[0] else "images_present" if request.ctx.images else "" if request.ctx.emulate_tools else "tools_not_emulated"
        attempt = request.attempt(reason, None) if reason else self._try_resume(request, start, v2=v2)
        attempt._meta = dlog.DecisionLogMeta(prepare_ms=dlog.elapsed_ms(start)) if attempt._meta is dlog.EMPTY_DECISION_META else attempt._meta
        self._log_start(attempt, attempt._target.key if attempt._target else None, v2=v2)
        return attempt
    def _shape_key(self, req: ResumeRequest) -> tuple[str, str] | None:
        ctx, identity = req.ctx, getattr(req.ctx, "resident_identity", None)
        scoped = getattr(identity, "scoped_session_id", "")
        if getattr(ctx, "conversation_ephemeral", True) or getattr(identity, "ephemeral", True) or not (isinstance(scoped, str) and scoped):
            return None
        return scoped, plan.shape_fingerprint(plan.TurnShape(ctx.model, ctx.effort, req.cwd, ctx.emulate_tools, (ctx.tool_schemas, getattr(ctx, "tool_choice", None))))
    def _target_entry(self, req: ResumeRequest, key: tuple[str, str], v2: bool) -> tuple[CommitTarget, tuple[ConversationRecord | None, int] | None]:
        if v2:
            v2_ctx = V2LeaseContext(key, 0, "", req.operation_id or str(getattr(req.ctx, "operation_id", "") or ""))
            return CommitTarget(self._store, key, key[1], req.prompt, 0, 0, False, self._v2_enabled, self._exit_grace_s, v2_ctx, self._ledger_v2), self._store.peek_v2(key)
        return CommitTarget(self._store, key, key[1], req.prompt, self._store.epoch, 0, False, self._enabled, self._exit_grace_s), (self._store.peek(key), 0)
    def _try_resume(self, req: ResumeRequest, start: float, *, v2: bool = False) -> ResumeAttempt:
        if (key := self._shape_key(req)) is None:
            return req.attempt("no_identity", None)
        target, entry = self._target_entry(req, key, v2)
        if entry is None or (record := entry[0]) is None:
            return req.attempt("no_record", target)
        policy, ts = (dlog.build_echo_policy(self._flag_store.current(), req.ctx.tool_schemas) if self._flag_store else None), time.perf_counter()
        decision = plan.select_delta(req.prompt, key[1], record.checkpoint, policy=policy)
        meta, lease = dlog.make_decision_meta(decision, start, dlog.elapsed_ms(ts), req.prompt, record.checkpoint.length), target.v2_ctx
        if decision.reason != "resumed":
            if lease is not None:
                resolve_v2_prepare_conflict(decision.reason, has_acked=True, operation_id=lease.operation_id)
                raise resolve_v2_lease_failure(lease.operation_id, decision.reason)
            return req.attempt(decision.reason, target).with_meta(meta)
        if lease is not None:
            epoch, lease = 0, V2LeaseContext(key, entry[1], uuid.uuid4().hex, lease.operation_id)
        elif (epoch := self._store.claim(key, record)) is None:
            return req.attempt("claim_lost", target).with_meta(meta)
        return req.attempt(decision.reason, replace(target, expected_epoch=epoch, prev_input_tokens=record.input_tokens, is_resume=True, v2_ctx=lease), record.cid, decision.delta).with_meta(meta)
