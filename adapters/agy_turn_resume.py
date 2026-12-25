"""Coordinator for agy conversation resume: delta send, replay fallback, commit."""

from __future__ import annotations

import hashlib
import logging
import subprocess
import threading
from dataclasses import dataclass, is_dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast, final

from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.agy_resume_plan import TurnShape, build_echo, make_checkpoint, select_delta, shape_fingerprint
from core.agy_resume_policy import agy_resume_config_sha256, agy_resume_enabled
from core.backend_adapter import TurnContext, TurnResult

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from adapters.agy_config import AgyConfigSnapshot
    from core.agy_clean_home import AgyTurnIsolation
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

    def settle(self, process: subprocess.Popen[bytes], result: TurnResult) -> TurnResult:
        target = self._target
        if target is None:
            return result
        record, reason = self._build_record(result, target)
        if record is not None:
            reason = _exit_reason(process, target.exit_grace_s)
        if record is None or reason:
            _log_decision(self, "skip", reason, self.guard.cid or "")
        elif target.store.commit(target.key, record, expected_epoch=target.expected_epoch, is_enabled=target.enabled):
            _log_decision(self, "commit", "committed", record.cid)
        else:
            _log_decision(self, "skip", "epoch_stale" if target.enabled() else "flag_off_inflight", record.cid)
        return result

    def _build_record(self, result: TurnResult, target: CommitTarget) -> tuple[ConversationRecord | None, str]:
        cid, reason = self.guard.cid, _reject_reason(result, self.guard)
        if reason or not cid:
            return None, reason or "guard_rejected"
        echo = build_echo(result.text, tuple(tc.function.name for tc in result.tool_calls if tc.function.name))
        if not echo:
            return None, "empty_echo"
        tokens = result.usage.input_tokens
        if target.is_resume and tokens < target.prev_input_tokens:
            return None, "context_shrunk"
        checkpoint = make_checkpoint(target.prompt, target.fingerprint, echo)
        return ConversationRecord(cid=cid, checkpoint=checkpoint, input_tokens=tokens), ""


def _reject_reason(result: TurnResult, guard: ResumeLineGuard) -> str:
    if result.rc != 0 or bool(result.err) or result.state != "done":
        return "turn_failed"
    if not guard.ended_on_result or not guard.cid or guard.tainted:
        return "guard_rejected"
    return ""


def _with_cid(ctx: TurnContext, cid: str) -> TurnContext:
    """Возвращает копию контекста с заменённым conversation_id (dataclass или SimpleNamespace)."""
    if is_dataclass(ctx) and not isinstance(ctx, type):
        return replace(ctx, conversation_id=cid)
    return cast("TurnContext", cast("object", SimpleNamespace(**{**vars(ctx), "conversation_id": cid})))


def _exit_reason(process: subprocess.Popen[bytes], grace_s: float) -> str:
    try:
        rc = process.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        return "exit_timeout"
    return "exit_nonzero" if rc != 0 else ""


def _log_decision(attempt: ResumeAttempt, action: str, reason: str, cid: str = "") -> None:
    cid_sha8 = hashlib.sha256(cid.encode()).hexdigest()[:8] if cid else ""
    logging.getLogger(__name__).info(
        "agy_resume_decision action=%s reason=%s model=%s prompt_len=%d delta_len=%d cid_sha8=%s",
        action, reason, attempt._model, attempt._full_prompt_len, len(attempt.prompt), cid_sha8,
    )


@final
class AgyTurnResume:
    def __init__(
        self, store: AgyConversationStore | None = None, *,
        enabled: Callable[[], bool] = agy_resume_enabled, exit_grace_s: float = 2.0,
    ) -> None:
        self._store = store if store is not None else AgyConversationStore()
        self._enabled = enabled
        self._exit_grace_s = float(exit_grace_s)
        self._config_sha: str | None = None
        self._lock = threading.Lock()

    def run(self, request: ResumeRequest, execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
        attempt, key, fp = self._prepare(request)
        self._log_start(attempt, key)
        if not attempt.is_resume:
            return execute(attempt)
        try:
            return execute(attempt)
        except ResumeCidMismatch:
            reason = "cid_mismatch"
        except BrokenPipeError:
            reason = "broken_pipe"
        assert key is not None
        replay = self._make_replay(request, key, fp, reason)
        _log_decision(replay, "fallback", reason)
        return execute(replay)

    def _log_start(self, attempt: ResumeAttempt, key: tuple[str, str] | None) -> None:
        reason = attempt._reason
        if reason == "flag_off" or (reason == "zero_canon" and not self._enabled()):
            return
        action = "resume" if attempt.is_resume else ("bypass" if key is None else "replay")
        _log_decision(attempt, action, reason, attempt.ctx.conversation_id)

    def close(self) -> None:
        self._store.clear()

    def _sync_enabled(self) -> tuple[bool, bool]:
        is_on = self._enabled()
        config_changed = False
        if self._enabled is agy_resume_enabled:
            with self._lock:
                cur_sha = agy_resume_config_sha256()
                if self._config_sha is not None and cur_sha != self._config_sha:
                    self._store.clear()
                    config_changed = True
                self._config_sha = cur_sha
        if config_changed:
            logging.getLogger(__name__).info("agy_resume_decision action=clear reason=config_changed")
        if not is_on:
            self._store.clear()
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
        is_on, _ = self._sync_enabled()
        if not is_on:
            return "flag_off"
        return self._bypass_reason(request)

    def _make_bypass(self, request: ResumeRequest, reason: str) -> ResumeAttempt:
        ctx, guard = _with_cid(request.ctx, ""), ResumeLineGuard(enabled=False)
        return ResumeAttempt(ctx, request.prompt, False, guard, None, reason, ctx.model, len(request.prompt))

    def _make_replay(self, request: ResumeRequest, key: tuple[str, str], fp: str, reason: str) -> ResumeAttempt:
        prompt, epoch = request.prompt, self._store.current_epoch()
        target = CommitTarget(self._store, key, fp, prompt, epoch, 0, False, self._enabled, self._exit_grace_s)
        ctx, guard = _with_cid(request.ctx, ""), ResumeLineGuard(enabled=True)
        return ResumeAttempt(ctx, prompt, False, guard, target, reason, ctx.model, len(prompt))

    def _prepare(self, request: ResumeRequest) -> tuple[ResumeAttempt, tuple[str, str] | None, str]:
        reason = self._gate_reason(request)
        if reason:
            return self._make_bypass(request, reason), None, ""
        ctx = request.ctx
        tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
        fp = shape_fingerprint(TurnShape(ctx.model, ctx.effort, request.cwd, ctx.emulate_tools, tools))
        key = (str(getattr(ctx.resident_identity, "scoped_session_id", "")), fp)
        return self._try_resume(request, key, fp), key, fp

    def _try_resume(self, request: ResumeRequest, key: tuple[str, str], fp: str) -> ResumeAttempt:
        record = self._store.peek(key)
        if record is None:
            return self._make_replay(request, key, fp, "no_record")
        decision = select_delta(request.prompt, fp, record.checkpoint)
        if decision.reason != "resumed":
            return self._make_replay(request, key, fp, decision.reason)
        epoch = self._store.claim(key, record)
        if epoch is None:
            return self._make_replay(request, key, fp, "claim_lost")
        prompt, tokens = request.prompt, record.input_tokens
        target = CommitTarget(self._store, key, fp, prompt, epoch, tokens, True, self._enabled, self._exit_grace_s)
        ctx = _with_cid(request.ctx, record.cid)
        guard = ResumeLineGuard(expected_cid=record.cid, enabled=True)
        return ResumeAttempt(ctx, decision.delta, True, guard, target, decision.reason, ctx.model, len(prompt))
