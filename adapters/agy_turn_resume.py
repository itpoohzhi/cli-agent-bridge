"""Coordinator for agy conversation resume: delta send, replay fallback, commit."""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass, is_dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, final

from adapters import agy_resume_decision_log as dlog
from adapters.agy_resume_config_io import agy_resume_config_sha256
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard, ResumeStreamTainted
from adapters.agy_resume_lifecycle import ResumeLifecycleGate
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta, shape_fingerprint
from core.agy_resume_policy import agy_resume_enabled
from core.backend_adapter import BackendUnavailable, TurnContext, TurnResult

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from adapters.agy_config import AgyConfigSnapshot
    from core.agy_clean_home import AgyTurnIsolation
    from core.agy_tool_guard_flags import AgyFlagSnapshotStore
    from core.lossless_turn_delivery import TurnFramePlan


@dataclass(frozen=True, slots=True)
class ResumeRequest:
    ctx: TurnContext
    prompt: str
    cwd: str
    is_zero_canon: bool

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
    _meta: dlog.DecisionLogMeta = dlog.EMPTY_DECISION_META

    def with_meta(self, meta: dlog.DecisionLogMeta) -> ResumeAttempt:
        self._meta = meta
        return self

    def settle(self, process: subprocess.Popen[bytes], result: TurnResult) -> TurnResult:
        target = self._target
        if target is None:
            return result
        record, reason = self._build_record(result, target)
        reason = reason if record is None else _exit_reason(process, target.exit_grace_s)
        if record is None or reason:
            dlog.log_attempt_decision(self, "skip", reason, self.guard.cid or "")
        elif target.store.commit(target.key, record, expected_epoch=target.expected_epoch, is_enabled=target.enabled):
            dlog.log_attempt_decision(self, "commit", "committed", record.cid)
        else:
            dlog.log_attempt_decision(self, "skip", "epoch_stale" if target.enabled() else "flag_off_inflight", record.cid)
        return result

    def _build_record(self, result: TurnResult, target: CommitTarget) -> tuple[ConversationRecord | None, str]:
        cid, reason = self.guard.cid, _reject_reason(result, self.guard)
        if reason or not cid:
            return None, reason or "guard_rejected"
        echo = build_echo(result.text, (), tool_calls=result.tool_calls)
        if not echo:
            return None, "empty_echo"
        tokens = result.usage.input_tokens
        if target.is_resume and tokens < target.prev_input_tokens:
            return None, "context_shrunk"
        checkpoint = make_checkpoint(target.prompt, target.fingerprint, echo)
        if not checkpoint.digest or not checkpoint.echo:
            return None, "checkpoint_failed"
        return ConversationRecord(cid=cid, checkpoint=checkpoint, input_tokens=tokens), ""


def _reject_reason(result: TurnResult, guard: ResumeLineGuard) -> str:
    if result.rc != 0 or bool(result.err) or result.state != "done":
        return "turn_failed"
    return "guard_rejected" if not guard.ended_on_result or not guard.cid or guard.tainted else ""

def _with_cid(ctx: TurnContext, cid: str) -> TurnContext:
    """Возвращает копию контекста с заменённым conversation_id (dataclass или SimpleNamespace)."""
    if is_dataclass(ctx) and not isinstance(ctx, type):
        return replace(ctx, conversation_id=cid)
    return cast("TurnContext", cast("object", SimpleNamespace(**{**vars(ctx), "conversation_id": cid})))

def _exit_reason(process: subprocess.Popen[bytes], grace_s: float) -> str:
    try:
        return "exit_nonzero" if process.wait(timeout=grace_s) != 0 else ""
    except subprocess.TimeoutExpired:
        return "exit_timeout"

@final
class AgyTurnResume:
    def __init__(self, store: AgyConversationStore | None = None, *,
                 enabled: Callable[[], bool] = agy_resume_enabled, exit_grace_s: float = 2.0,
                 flag_store: AgyFlagSnapshotStore | None = None, owns_flag_store: bool = False) -> None:
        self._store = store if store is not None else AgyConversationStore()
        self._enabled, self._exit_grace_s = enabled, float(exit_grace_s)
        self._flag_store, self._owns_flag_store = flag_store, bool(owns_flag_store)
        self._config_sha: str | None = None
        self._lifecycle, self._lock = ResumeLifecycleGate(), threading.Lock()

    def run(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        attempt, key, fp = self._prepare(request)
        self._log_start(attempt, key)
        if not attempt.is_resume:
            return execute(attempt)
        pinned_epoch = attempt._target.expected_epoch if attempt._target is not None else None
        try:
            return execute(attempt)
        except (ResumeCidMismatch, BrokenPipeError) as exc:
            if self._lifecycle.is_closed() or self._lifecycle.is_draining():
                raise BackendUnavailable("agy_draining_or_overloaded") from exc
            if bool(getattr(attempt.guard, "emitted", False)):
                raise ResumeStreamTainted("agy_resume_stream_tainted") from exc
            reason = "cid_mismatch" if isinstance(exc, ResumeCidMismatch) else "broken_pipe"
        assert key is not None
        replay = self._make_replay(request, key, fp, reason, expected_epoch=pinned_epoch).with_meta(attempt._meta)
        replay._is_replay = True
        dlog.log_attempt_decision(replay, "fallback", reason)
        return execute(replay)

    def run_spawn(self, spawn: Callable[[], subprocess.Popen[bytes]],
                  register: Callable[[int], None], *, is_replay: bool = False) -> subprocess.Popen[bytes]:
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
        is_on = self._enabled()
        if not is_on:
            self._store.clear()
        if not is_on or self._enabled is not agy_resume_enabled:
            return is_on, False
        cur_sha = agy_resume_config_sha256()
        with self._lock:
            config_changed = self._config_sha is not None and cur_sha != self._config_sha
            self._config_sha = cur_sha
            if config_changed:
                self._store.clear()
        if config_changed:
            dlog.log_resume_decision("clear", "config_changed")
        return is_on, config_changed

    def _bypass_reason(self, request: ResumeRequest) -> str:
        if request.ctx.images:
            return "images_present"
        if not request.ctx.emulate_tools:
            return "tools_not_emulated"
        identity = getattr(request.ctx, "resident_identity", None)
        ephemeral = bool(getattr(request.ctx, "conversation_ephemeral", True))
        if identity is None or ephemeral or bool(getattr(identity, "ephemeral", True)):
            return "no_identity"
        scoped = getattr(identity, "scoped_session_id", "")
        return "" if isinstance(scoped, str) and scoped else "no_identity"

    def _gate_reason(self, request: ResumeRequest) -> str:
        if request.is_zero_canon:
            return "zero_canon"
        return self._bypass_reason(request) if self._sync_enabled()[0] else "flag_off"

    def _make_bypass(self, request: ResumeRequest, reason: str) -> ResumeAttempt:
        ctx, guard = _with_cid(request.ctx, ""), ResumeLineGuard(enabled=False)
        return ResumeAttempt(ctx, request.prompt, False, guard, None, reason, ctx.model, len(request.prompt))

    def _make_replay(self, request: ResumeRequest, key: tuple[str, str], fp: str, reason: str,
                     expected_epoch: int | None = None) -> ResumeAttempt:
        prompt, epoch = request.prompt, self._store.current_epoch() if expected_epoch is None else expected_epoch
        target = CommitTarget(self._store, key, fp, prompt, epoch, 0, False, self._enabled, self._exit_grace_s)
        ctx, guard = _with_cid(request.ctx, ""), ResumeLineGuard(enabled=True)
        return ResumeAttempt(ctx, prompt, False, guard, target, reason, ctx.model, len(prompt))

    def _prepare(self, request: ResumeRequest) -> tuple[ResumeAttempt, tuple[str, str] | None, str]:
        t0, reason = time.perf_counter(), self._gate_reason(request)
        if reason:
            return self._make_bypass(request, reason).with_meta(dlog.DecisionLogMeta(prepare_ms=dlog.elapsed_ms(t0))), None, ""
        ctx = request.ctx
        tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
        fp = shape_fingerprint(TurnShape(ctx.model, ctx.effort, request.cwd, ctx.emulate_tools, tools))
        key = (str(getattr(ctx.resident_identity, "scoped_session_id", "")), fp)
        return self._try_resume(request, key, fp, t0), key, fp

    def _try_resume(self, request: ResumeRequest, key: tuple[str, str], fp: str, t0: float) -> ResumeAttempt:
        record = self._store.peek(key)
        if record is None:
            return self._make_replay(request, key, fp, "no_record").with_meta(dlog.DecisionLogMeta(prepare_ms=dlog.elapsed_ms(t0)))
        policy = dlog.build_echo_policy(self._flag_store.current(), request.ctx.tool_schemas) if self._flag_store else None
        ts = time.perf_counter()
        decision = select_delta(request.prompt, fp, record.checkpoint, policy=policy)
        meta = dlog.make_decision_meta(decision, t0, dlog.elapsed_ms(ts), request.prompt, record.checkpoint.length)
        if decision.reason != "resumed":
            return self._make_replay(request, key, fp, decision.reason).with_meta(meta)
        epoch = self._store.claim(key, record)
        if epoch is None:
            return self._make_replay(request, key, fp, "claim_lost").with_meta(meta)
        prompt, tokens = request.prompt, record.input_tokens
        target = CommitTarget(self._store, key, fp, prompt, epoch, tokens, True, self._enabled, self._exit_grace_s)
        ctx, guard = _with_cid(request.ctx, record.cid), ResumeLineGuard(expected_cid=record.cid, enabled=True)
        return ResumeAttempt(ctx, decision.delta, True, guard, target, decision.reason, ctx.model, len(prompt), False, meta)
