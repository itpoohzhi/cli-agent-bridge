from __future__ import annotations

import threading
import time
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
from core.agy_resume_policy import agy_resume_enabled
from core.backend_adapter import BackendUnavailable, TurnContext, TurnResult

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from adapters.agy_config import AgyConfigSnapshot
    from core.agy_clean_home import AgyTurnIsolation
    from core.agy_tool_guard_flags import AgyFlagSnapshotStore
    from core.lossless_turn_delivery import TurnFramePlan

def _reject_reason(result: TurnResult, guard: ResumeLineGuard) -> str:
    if result.rc != 0 or bool(result.err) or result.state != "done":
        return "turn_failed"
    return "guard_rejected" if not guard.ended_on_result or not guard.cid or guard.tainted else ""

@dataclass(frozen=True, slots=True)
class ResumeRequest:
    ctx: TurnContext
    prompt: str
    cwd: str
    is_zero_canon: bool

    def attempt(self, reason: str, target: CommitTarget | None, cid: str = "", delta: str = "") -> ResumeAttempt:
        if is_dataclass(self.ctx) and not isinstance(self.ctx, type):
            ctx = replace(self.ctx, conversation_id=cid)
        else:
            clone = SimpleNamespace(**{**vars(self.ctx), "conversation_id": cid})
            ctx = cast("TurnContext", cast("object", clone))
        guard = ResumeLineGuard(cid, enabled=target is not None)
        prompt = delta if cid else self.prompt
        return ResumeAttempt(ctx, prompt, bool(cid), guard, target, reason, ctx.model, len(self.prompt))


@dataclass(frozen=True, slots=True)
class AgyLaunch:
    snap: AgyConfigSnapshot
    plan: TurnFramePlan
    iso: AgyTurnIsolation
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

    def commit(self, proc: Popen[bytes], record: ConversationRecord) -> str:
        try:
            if proc.wait(timeout=self.exit_grace_s) != 0:
                return "exit_nonzero"
        except TimeoutExpired:
            return "exit_timeout"
        epoch, check = self.expected_epoch, self.enabled
        if self.store.commit(self.key, record, expected_epoch=epoch, is_enabled=check):
            return ""
        return "epoch_stale" if self.enabled() else "flag_off_inflight"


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
        if self.anchor_idx is None or anchor_idx > self.anchor_idx:
            self.anchor_idx = anchor_idx

    def with_meta(self, meta: dlog.DecisionLogMeta) -> ResumeAttempt:
        self._meta = meta
        return self

    def settle(self, process: Popen[bytes], result: TurnResult) -> TurnResult:
        if target := self._target:
            reason = self._commit(target, process, result)
            action = "skip" if reason else "commit"
            dlog.log_attempt_decision(self, action, reason or "committed", self.guard.cid)
        return result

    def _commit(self, dst: CommitTarget, proc: Popen[bytes], result: TurnResult) -> str:
        guard = self.guard
        if reason := _reject_reason(result, guard):
            return reason
        if not (echo := plan.build_echo(result.text, tool_calls=result.tool_calls)):
            return "empty_echo"
        tokens = result.usage.input_tokens
        if dst.is_resume and tokens < dst.prev_input_tokens:
            return "context_shrunk"
        checkpoint = plan.make_checkpoint(dst.prompt, dst.fingerprint, echo)
        if not checkpoint.digest or not checkpoint.echo:
            return "checkpoint_failed"
        return dst.commit(proc, ConversationRecord(guard.cid, checkpoint, tokens))


class _ResumeOptions(TypedDict, total=False):
    enabled: Callable[[], bool]
    exit_grace_s: float


@final
class AgyTurnResume:
    def __init__(
        self, store: AgyConversationStore | None = None, *,
        anchor_provider: Callable[[str], int | None] | None = None,
        flag_store: AgyFlagSnapshotStore | None = None, owns_flag_store: bool = False,
        **options: Unpack[_ResumeOptions],
    ) -> None:
        self._store = store if store is not None else AgyConversationStore()
        self._enabled = options.get("enabled", agy_resume_enabled)
        self._exit_grace_s = float(options.get("exit_grace_s", 2.0))
        self._flag_store, self._owns_flag_store = flag_store, owns_flag_store
        self._anchor_provider = anchor_provider
        self._config_sha: str | None = None
        self._config_v2: str | None = None
        self._lifecycle, self._lock = ResumeLifecycleGate(), threading.Lock()

    def run(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        attempt = self._prepare(request)
        target = attempt._target
        if not attempt.is_resume or target is None:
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
        fresh = replace(target, prev_input_tokens=0, is_resume=False)
        replay = request.attempt(reason, fresh).with_meta(attempt._meta)
        replay._is_replay = True
        dlog.log_attempt_decision(replay, "fallback", reason)
        return execute(replay)

    def run_spawn(self, spawn: Callable[[], Popen[bytes]], register: Callable[[int], None],
                  *, is_replay: bool = False) -> Popen[bytes]:
        return self._lifecycle.run_spawn(spawn, register, is_replay=is_replay)

    def _log_start(self, attempt: ResumeAttempt, key: tuple[str, str] | None) -> None:
        if attempt._reason != "flag_off" and (attempt._reason != "zero_canon" or self._enabled()):
            action = "resume" if attempt.is_resume else ("bypass" if key is None else "replay")
            dlog.log_attempt_decision(attempt, action, attempt._reason, attempt.ctx.conversation_id)

    def begin_drain(self) -> None:
        self._lifecycle.begin_drain(self._store.clear)
        if self._owns_flag_store and self._flag_store is not None:
            self._flag_store.stop()

    def close(self) -> None:
        self._lifecycle.close(self._store.clear)
        if self._owns_flag_store and self._flag_store is not None:
            self._flag_store.stop()

    def _sync_enabled(self) -> tuple[bool, bool]:
        if not (is_on := self._enabled()):
            self._store.clear()
        if not is_on or self._enabled is not agy_resume_enabled:
            return is_on, False
        with self._lock:
            changed, self._config_sha, self._config_v2 = sync_resume_config_digests(
                self._config_sha, self._config_v2, agy_resume_config_sha256
            )
            if changed:
                self._store.clear()
        if changed:
            dlog.log_resume_decision("clear", "config_changed")
        return is_on, changed

    def _prepare(self, request: ResumeRequest) -> ResumeAttempt:
        start = time.perf_counter()
        if request.is_zero_canon:
            attempt = request.attempt("zero_canon", None)
        elif not self._sync_enabled()[0]:
            attempt = request.attempt("flag_off", None)
        elif request.ctx.images:
            attempt = request.attempt("images_present", None)
        elif not request.ctx.emulate_tools:
            attempt = request.attempt("tools_not_emulated", None)
        else:
            attempt = self._try_resume(request, start)
        if attempt._meta is dlog.EMPTY_DECISION_META:
            attempt._meta = dlog.DecisionLogMeta(prepare_ms=dlog.elapsed_ms(start))
        self._log_start(attempt, attempt._target.key if attempt._target else None)
        return attempt

    def _try_resume(self, req: ResumeRequest, start: float) -> ResumeAttempt:
        ctx, store = req.ctx, self._store
        identity = getattr(ctx, "resident_identity", None)
        scoped = getattr(identity, "scoped_session_id", "")
        ephemeral = getattr(ctx, "conversation_ephemeral", True)
        valid = isinstance(scoped, str) and scoped
        if any((ephemeral, getattr(identity, "ephemeral", True), not valid)):
            return req.attempt("no_identity", None)
        tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
        spec = plan.TurnShape(ctx.model, ctx.effort, req.cwd, ctx.emulate_tools, tools)
        fp, full = plan.shape_fingerprint(spec), req.prompt
        key, on, grace = (scoped, fp), self._enabled, self._exit_grace_s
        target = CommitTarget(store, key, fp, full, store.epoch, 0, False, on, grace)
        if (record := store.peek(key)) is None:
            return req.attempt("no_record", target)
        policy = dlog.build_echo_policy(self._flag_store.current(), ctx.tool_schemas) if self._flag_store else None
        ts = time.perf_counter()
        decision = plan.select_delta(full, fp, record.checkpoint, policy=policy)
        meta = dlog.make_decision_meta(decision, start, dlog.elapsed_ms(ts), full, record.checkpoint.length)
        if decision.reason != "resumed":
            return req.attempt(decision.reason, target).with_meta(meta)
        if (epoch := store.claim(key, record)) is None:
            return req.attempt("claim_lost", target).with_meta(meta)
        target = replace(target, expected_epoch=epoch, prev_input_tokens=record.input_tokens, is_resume=True)
        return req.attempt(decision.reason, target, record.cid, decision.delta).with_meta(meta)
