from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import patch

import pytest

from adapters import agy_resume_decision_log as dlog
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeStreamTainted
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.agy_resume_plan import TurnShape, shape_fingerprint
from core.backend_adapter import TurnContext, TurnResult, Usage

_PROMPT_T1 = "turn-1 prompt"
_ECHO_T1 = "echo-1"
_PROMPT_T2 = f"{_PROMPT_T1}\n\n[assistant]\n{_ECHO_T1}\n\n[user]\nturn-2 follow-up"
_DELTA_T2 = f"\n\n[assistant]\n{_ECHO_T1}\n\n[user]\nturn-2 follow-up"
_CID_T1 = "cid-1"
_CWD = "repo"


@dataclass(frozen=True)
class _Identity:
    scoped_session_id: str
    ephemeral: bool = False


class _FakeProc:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.wait_calls: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        return self.code


def _ctx(prompt: str, ident: _Identity) -> TurnContext:
    return TurnContext(
        model="m",
        effort="e",
        prompt=prompt,
        emulate_tools=True,
        resident_identity=cast("Any", ident),
        owner_hash="owner",
        conversation_ephemeral=False,
    )


def _req(prompt: str, ident: _Identity) -> ResumeRequest:
    return ResumeRequest(ctx=_ctx(prompt, ident), prompt=prompt, cwd=_CWD, is_zero_canon=False)


def _store_key(prompt: str, ident: _Identity) -> tuple[str, str]:
    ctx = _ctx(prompt, ident)
    tools = (ctx.tool_schemas, getattr(ctx, "tool_choice", None))
    fp = shape_fingerprint(TurnShape(ctx.model, ctx.effort, _CWD, ctx.emulate_tools, tools))
    return (ident.scoped_session_id, fp)


def _feed_guard(attempt: ResumeAttempt, *, cid: str, terminal: bool) -> None:
    lines = [f'{{"type":"assistant","conversation_id":"{cid}","delta":"ok"}}']
    if terminal:
        lines.append(f'{{"type":"result","conversation_id":"{cid}"}}')
    list(attempt.guard.wrap(iter(lines)))


def _seed_turn1(resume: AgyTurnResume, store: AgyConversationStore, ident: _Identity) -> ConversationRecord:
    def execute_t1(attempt: ResumeAttempt) -> TurnResult:
        assert attempt.is_resume is False
        _feed_guard(attempt, cid=_CID_T1, terminal=True)
        res = TurnResult(state="done", rc=0, text=_ECHO_T1, usage=Usage(input_tokens=10))
        return attempt.settle(cast("Any", _FakeProc()), res)

    resume.run(_req(_PROMPT_T1, ident), execute_t1)
    record = store.peek(_store_key(_PROMPT_T1, ident))
    assert record is not None and record.cid == _CID_T1
    return record


@dataclass
class _ClaimSpy:
    claimed_epochs: list[int | None]
    commit_calls_after_claim: int = 0
    post_claim_restore: int = 0

    def check(self, store: AgyConversationStore, key: tuple[str, str]) -> None:
        if any(ep is not None for ep in self.claimed_epochs) and store.peek(key) is not None:
            self.post_claim_restore += 1


@dataclass(frozen=True)
class _T2Harness:
    resume: AgyTurnResume
    store: AgyConversationStore
    ident: _Identity
    spy: _ClaimSpy
    key: tuple[str, str]


def _run_t2_failure(case: str, h: _T2Harness) -> tuple[TurnResult | None, list[tuple[str, str]]]:
    logged: list[tuple[str, str]] = []
    real_log = dlog.log_attempt_decision

    def spy_log(attempt: Any, action: str, reason: str, cid: str = "", **kw: Any) -> None:
        logged.append((action, reason))
        real_log(attempt, action, reason, cid, **kw)

    def execute_t2(attempt: ResumeAttempt) -> TurnResult:
        assert attempt.is_resume is True and attempt.ctx.conversation_id == _CID_T1
        assert attempt.prompt == _DELTA_T2
        h.spy.check(h.store, h.key)
        if case in ("broken_pipe", "cid_mismatch"):
            _feed_guard(attempt, cid=_CID_T1, terminal=False)
            raise BrokenPipeError("delta pipe broken") if case == "broken_pipe" else ResumeCidMismatch("cid drifted")
        if case == "runtime_error":
            raise RuntimeError("boom after delta")
        _feed_guard(attempt, cid=_CID_T1, terminal=True)
        res = attempt.settle(cast("Any", _FakeProc()), TurnResult(state="done", rc=1, text="echo-2", usage=Usage(input_tokens=20)))
        h.spy.check(h.store, h.key)
        return res

    with patch.object(dlog, "log_attempt_decision", side_effect=spy_log):
        if case == "abort_settle_rc1":
            return h.resume.run(_req(_PROMPT_T2, h.ident), execute_t2), logged
        expected: type[BaseException] = ResumeStreamTainted if case in ("broken_pipe", "cid_mismatch") else RuntimeError
        with pytest.raises(expected):
            h.resume.run(_req(_PROMPT_T2, h.ident), execute_t2)
        return None, logged


@pytest.mark.parametrize("case", ["broken_pipe", "cid_mismatch", "runtime_error", "abort_settle_rc1"])
def test_claim_not_restored_after_post_delta_failure(case: str) -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity(f"scoped-{case}")
    key = _store_key(_PROMPT_T2, ident)
    _seed_turn1(resume, store, ident)

    spy = _ClaimSpy(claimed_epochs=[])
    real_claim = store.claim
    real_commit = store.commit

    def wrap_claim(k: tuple[str, str], rec: ConversationRecord) -> int | None:
        epoch = real_claim(k, rec)
        spy.claimed_epochs.append(epoch)
        return epoch

    def wrap_commit(k: tuple[str, str], rec: ConversationRecord, **kw: Any) -> bool:
        if spy.claimed_epochs:
            spy.commit_calls_after_claim += 1
        ok = real_commit(k, rec, **kw)
        spy.check(store, key)
        return ok

    with (
        patch.object(store, "claim", side_effect=wrap_claim),
        patch.object(store, "commit", side_effect=wrap_commit),
    ):
        result, logged = _run_t2_failure(case, _T2Harness(resume, store, ident, spy, key))

    spy.check(store, key)
    assert len(spy.claimed_epochs) == 1 and spy.claimed_epochs[0] is not None
    assert store.peek(key) is None and store.size() == 0
    assert spy.post_claim_restore == 0 and spy.commit_calls_after_claim == 0
    if case == "abort_settle_rc1":
        assert result is not None and result.rc == 1
        assert ("skip", "turn_failed") in logged


@pytest.mark.parametrize(
    ("exc_factory", "expected_reason"),
    [
        (lambda: BrokenPipeError("pipe reset"), "broken_pipe"),
        (lambda: ResumeCidMismatch("cid mismatch"), "cid_mismatch"),
    ],
)
def test_pre_emit_fallback_failure_never_restores_claimed_record(
    exc_factory: Any, expected_reason: str
) -> None:
    store = AgyConversationStore()
    resume = AgyTurnResume(store, enabled=lambda: True)
    ident = _Identity(f"scoped-fb-{expected_reason}")
    key = _store_key(_PROMPT_T2, ident)
    _seed_turn1(resume, store, ident)

    seen_resumes: list[bool] = []
    commit_after_claim = 0
    real_commit = store.commit

    def wrap_commit(k: tuple[str, str], rec: ConversationRecord, **kw: Any) -> bool:
        nonlocal commit_after_claim
        commit_after_claim += 1
        return real_commit(k, rec, **kw)

    def execute_t2(attempt: ResumeAttempt) -> TurnResult:
        seen_resumes.append(attempt.is_resume)
        assert store.peek(key) is None
        if attempt.is_resume:
            raise exc_factory()
        _feed_guard(attempt, cid="cid-2", terminal=True)
        failed = TurnResult(state="done", rc=1, text="echo-2", usage=Usage(input_tokens=20))
        return attempt.settle(cast("Any", _FakeProc()), failed)

    with patch.object(store, "commit", side_effect=wrap_commit):
        res = resume.run(_req(_PROMPT_T2, ident), execute_t2)

    assert seen_resumes == [True, False] and res.rc == 1
    assert store.peek(key) is None and store.size() == 0 and commit_after_claim == 0
