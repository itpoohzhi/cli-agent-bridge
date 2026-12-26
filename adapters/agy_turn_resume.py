from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, is_dataclass, replace
from hashlib import sha256
from subprocess import Popen, TimeoutExpired
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, final

from adapters.agy_resume_config_io import agy_resume_config_sha256
from adapters.agy_resume_config_io import sync_resume_config_digests
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard
from adapters.agy_resume_guard import ResumeStreamTainted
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
    from core.lossless_turn_delivery import TurnFramePlan

_log = logging.getLogger(__name__)
_FMT = "agy_resume_decision action=%s reason=%s model=%s prompt_len=%d delta_len=%d cid_sha8=%s"


@dataclass(frozen=True, slots=True)
class ResumeRequest:
    ctx: TurnContext
    prompt: str
    cwd: str
    is_zero_canon: bool

    def attempt(
        self, reason: str, target: CommitTarget | None, cid: str = "", delta: str = ""
    ) -> ResumeAttempt:
        if is_dataclass(self.ctx) and not isinstance(self.ctx, type):
            ctx = replace(self.ctx, conversation_id=cid)
        else:
            clone = SimpleNamespace(**{**vars(self.ctx), "conversation_id": cid})
            ctx = cast("TurnContext", cast("object", clone))
        guard = ResumeLineGuard(cid, enabled=target is not None)
        prompt = delta if cid else self.prompt
        return ResumeAttempt(
            ctx, prompt, bool(cid), guard, target, reason, ctx.model, len(self.prompt)
        )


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

    def mark_emitted(self) -> None:
        self.reasoning_emitted = True

    def note_post_ack_anchor(self, anchor_idx: int) -> None:
        if self.anchor_idx is None or anchor_idx > self.anchor_idx:
            self.anchor_idx = anchor_idx

    def _log(self, action: str, reason: str) -> None:
        cid = self.guard.cid or self.ctx.conversation_id
        digest = sha256(cid.encode()).hexdigest()[:8] if cid else ""
        sizes = self._full_prompt_len, len(self.prompt)
        _log.info(_FMT, action, reason, self._model, *sizes, digest)

    def settle(self, process: Popen[bytes], result: TurnResult) -> TurnResult:
        if target := self._target:
            reason = self._commit(target, process, result)
            self._log("skip" if reason else "commit", reason or "committed")
        return result

    def _commit(self, dst: CommitTarget, proc: Popen[bytes], result: TurnResult) -> str:
        guard = self.guard
        if any((result.rc != 0, result.err, result.state != "done")):
            return "turn_failed"
        if not guard.cid or not guard.ended_on_result or guard.tainted:
            return "guard_rejected"
        if not (echo := plan.build_echo(result.text, tool_calls=result.tool_calls)):
            return "empty_echo"
        tokens = result.usage.input_tokens
        if dst.is_resume and tokens < dst.prev_input_tokens:
            return "context_shrunk"
        checkpoint = plan.make_checkpoint(dst.prompt, dst.fingerprint, echo)
        if not checkpoint.digest or not checkpoint.echo:
            return "checkpoint_failed"
        return dst.commit(proc, ConversationRecord(guard.cid, checkpoint, tokens))


@final
class AgyTurnResume:
    def __init__(
        self,
        store: AgyConversationStore | None = None,
        *,
        enabled: Callable[[], bool] = agy_resume_enabled,
        exit_grace_s: float = 2.0,
        anchor_provider: Callable[[str], int | None] | None = None,
    ) -> None:
        self._store = store if store is not None else AgyConversationStore()
        self._enabled, self._exit_grace_s = enabled, float(exit_grace_s)
        self._anchor_provider = anchor_provider
        self._config_sha: str | None = None
        self._config_v2: str | None = None
        self._lifecycle, self._lock = ResumeLifecycleGate(), threading.Lock()

    def run(
        self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]
    ) -> TurnResult:
        attempt = self._prepare(request)
        target = attempt._target
        if not attempt.is_resume or target is None:
            return execute(attempt)
        try:
            return execute(attempt)
        except (ResumeCidMismatch, BrokenPipeError) as exc:
            if self._lifecycle.is_closed() or self._lifecycle.is_draining():
                raise BackendUnavailable("agy_draining_or_overloaded") from exc
            if attempt.reasoning_emitted or bool(
                getattr(attempt.guard, "emitted", False)
            ):
                raise ResumeStreamTainted("agy_resume_stream_tainted") from exc
            mismatch = isinstance(exc, ResumeCidMismatch)
        reason = "cid_mismatch" if mismatch else "broken_pipe"
        fresh = replace(target, prev_input_tokens=0, is_resume=False)
        replay = request.attempt(reason, fresh)
        replay._is_replay = True
        replay._log("fallback", reason)
        return execute(replay)

    def run_spawn(
        self,
        spawn: Callable[[], Popen[bytes]],
        register: Callable[[int], None],
        *,
        is_replay: bool = False,
    ) -> Popen[bytes]:
        return self._lifecycle.run_spawn(spawn, register, is_replay=is_replay)

    def begin_drain(self) -> None:
        self._lifecycle.begin_drain(self._store.clear)

    def close(self) -> None:
        self._lifecycle.close(self._store.clear)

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
            _log.info("agy_resume_decision action=clear reason=config_changed")
        return is_on, changed

    def _prepare(self, request: ResumeRequest) -> ResumeAttempt:
        if request.is_zero_canon:
            attempt = request.attempt("zero_canon", None)
        elif not self._sync_enabled()[0]:
            return request.attempt("flag_off", None)
        elif request.ctx.images:
            attempt = request.attempt("images_present", None)
        elif not request.ctx.emulate_tools:
            attempt = request.attempt("tools_not_emulated", None)
        else:
            attempt = self._try_resume(request)
        if not request.is_zero_canon or self._enabled():
            action = "resume" if attempt.is_resume else "replay"
            attempt._log(action if attempt._target else "bypass", attempt._reason)
        return attempt

    def _try_resume(self, req: ResumeRequest) -> ResumeAttempt:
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
        decision = plan.select_delta(full, fp, record.checkpoint)
        if decision.reason != "resumed":
            return req.attempt(decision.reason, target)
        if (epoch := store.claim(key, record)) is None:
            return req.attempt("claim_lost", target)
        tokens = record.input_tokens
        target = CommitTarget(store, key, fp, full, epoch, tokens, True, on, grace)
        attempt = req.attempt(decision.reason, target, record.cid, decision.delta)
        if self._anchor_provider is not None:
            anchor = self._anchor_provider(record.cid)
            attempt.anchor_idx = anchor if anchor is not None and anchor >= 0 else None
        return attempt
