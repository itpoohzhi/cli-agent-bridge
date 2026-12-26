from __future__ import annotations
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_resume_guard import ResumeCidMismatch
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from core import resident_failover as failover
from core.agy_conversation_store import AgyConversationStore, ConversationRecord
from core.backend_adapter import TurnContext, TurnResult, Usage
from core.operation_ledger_v2 import OperationLedgerV2
from core.route_attempts import AttemptPhase, AttemptState, RouteRefusal
from core.stdio_resident.turn_error_sse import ResidentTurnError, TurnErrorResponse
from core.terminal_outcome_v2 import (
    LedgerBlockedError, OperationPhase, ResumeV2ConflictError,
    SubmissionUnknownError, TerminalOutcomeCode, parse_turn_record,
)
_P1 = "ORIGINAL_PREFIX\n" + "a" * 310_000
_DELTA = "\n\n[assistant]\ne0\n\n[user]\nu1"
_P2 = _P1 + _DELTA
_Key = tuple[str, str]

@dataclass(frozen=True)
class _Identity:
    scoped_session_id: str
    ephemeral: bool = False

@dataclass
class _Guard:
    cid: str = "acked-turn-1"
    ended_on_result: bool = True
    tainted: bool = False

class _FakeProc:
    def wait(self, timeout: float | None = None) -> int:
        return 0

@dataclass(frozen=True)
class _Rig:
    store: AgyConversationStore
    ledger: OperationLedgerV2
    resume: AgyTurnResume
    v2_on: dict[str, bool]
    key: _Key
    checkpoint: ConversationRecord

def _run(
    resume: AgyTurnResume, prompt: str, op_id: str,
    effect: Callable[[ResumeAttempt], None] | None = None, rc: int = 0,
) -> TurnResult:
    ctx = TurnContext(
        model="m", effort="e", prompt=prompt, images=(), emulate_tools=True,
        resident_identity=cast("Any", _Identity("scoped-1")), owner_hash="owner",
        conversation_id="", conversation_ephemeral=False,
    )

    def execute(attempt: ResumeAttempt) -> TurnResult:
        object.__setattr__(attempt, "guard", _Guard())
        if effect is not None:
            effect(attempt)
        result = TurnResult(state="done", rc=rc, text="e0", usage=Usage(input_tokens=1), err="failed" if rc else "")
        return attempt.settle(cast("Any", _FakeProc()), result)
    request = ResumeRequest(ctx=ctx, prompt=prompt, cwd="repo", is_zero_canon=False, operation_id=op_id)
    return resume.run(request, execute=execute)

def _make_rig(path: Path, prompt: str) -> _Rig:
    store = AgyConversationStore()
    v2_on = {"v": True}
    ledger = OperationLedgerV2(path, enabled=lambda: v2_on["v"], owner_token="qa")
    resume = AgyTurnResume(store, enabled=lambda: True, v2_enabled=lambda: v2_on["v"], ledger_v2=ledger)
    keys: list[_Key] = []

    def capture(attempt: ResumeAttempt) -> None:
        target = attempt._target  # pyright: ignore[reportPrivateUsage]
        assert target is not None
        keys.append(target.key)
    _run(resume, prompt, "op-t1", capture)
    (key,) = keys
    saved = store.peek_v2(key)
    assert saved is not None and saved[1] == 1
    return _Rig(store, ledger, resume, v2_on, key, saved[0])

@pytest.fixture
def rig(tmp_path: Path) -> _Rig:
    return _make_rig(tmp_path / "on.sqlite3", _P1)

def _off_resume(store: AgyConversationStore, path: Path) -> AgyTurnResume:
    ledger = OperationLedgerV2(path, enabled=lambda: False, owner_token="qa")
    return AgyTurnResume(store, enabled=lambda: True, v2_enabled=lambda: False, ledger_v2=ledger)

def _assert_ledger(rig: _Rig, op_id: str, phase: OperationPhase, code: TerminalOutcomeCode) -> None:
    record = rig.ledger.get_record(op_id)
    assert record is not None
    assert (record.phase, record.outcome_code, record.submit_count) == (phase, code.value, 1)

def _assert_reset(error: ResumeV2ConflictError, code: TerminalOutcomeCode) -> None:
    outcome = error.outcome
    assert (outcome.code, outcome.http_status) == (code, 409)
    assert outcome.headers_dict()["X-Resume-Reset"] == "cold"

def test_legacy_and_v2_namespaces_are_isolated(rig: _Rig, tmp_path: Path) -> None:
    path = tmp_path / "off.sqlite3"
    _run(_off_resume(rig.store, path), _P1, "op-off")
    assert not path.exists()
    assert rig.store.claim(rig.key, rig.checkpoint) is not None
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    _run(_off_resume(rig.store, path), _P1, "op-off-2")
    assert rig.store.clear_v2() == 1 and rig.store.size_v2() == 0
    assert rig.store.clear() == 1

def test_cas_lease_release_and_matching_update(rig: _Rig) -> None:
    assert rig.store.lease_v2(rig.key, 1, "") is None
    assert rig.store.lease_v2(rig.key, 0, "stale") is None
    assert rig.store.lease_v2(rig.key, 1, "owner") is not None
    assert rig.store.lease_v2(rig.key, 1, "other") is None
    assert rig.store.release_v2(rig.key, "owner")
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.store.lease_v2(rig.key, 1, "other") is not None
    assert rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=1, lease_token="other")[0]
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 2)
    lru = AgyConversationStore(max_entries=1)
    assert lru.ack_v2(("a", "f"), rig.checkpoint, expected_version=0, lease_token="")[0]
    assert lru.ack_v2(("b", "f"), rig.checkpoint, expected_version=0, lease_token="")[0]
    assert lru.size_v2() == 1 and lru.peek_v2(("a", "f")) is None
@pytest.mark.parametrize(("version", "token"), [(0, "owner"), (1, "other"), (1, "")])
def test_stale_writer_preserves_checkpoint(rig: _Rig, version: int, token: str) -> None:
    assert rig.store.lease_v2(rig.key, 1, "owner") is not None
    ack = rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=version, lease_token=token)
    assert ack == (False, "resume_conflict")
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)

def test_turn_failed_preserves_acked_checkpoint(rig: _Rig) -> None:
    def check_resume(attempt: ResumeAttempt) -> None:
        rec = rig.ledger.get_record("op-failed")
        assert rec is not None and rec.phase is OperationPhase.DISPATCHED
        assert attempt.is_resume is True
        assert (attempt.ctx.conversation_id, attempt.prompt) == ("acked-turn-1", _DELTA)

    assert _run(rig.resume, _P2, "op-failed", check_resume, rc=1).rc == 1
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    _assert_ledger(rig, "op-failed", OperationPhase.TERMINAL, TerminalOutcomeCode.TURN_FAILED)
def test_rewritten_prefix_never_replays_full_prompt(rig: _Rig) -> None:
    calls: list[ResumeAttempt] = []
    rewritten = _P2.replace("ORIGINAL_PREFIX", "REWRITTEN_PREFIX", 1)
    with pytest.raises(ResumeV2ConflictError) as caught:
        _run(rig.resume, rewritten, "op-rewritten", calls.append)
    _assert_reset(caught.value, TerminalOutcomeCode.PROMPT_REWRITTEN)
    assert calls == []
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.ledger.get_record("op-rewritten") is None

def test_settle_conflict_keeps_winner_without_submission_unknown(
    rig: _Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    winner = _make_rig(tmp_path / "winner.sqlite3", "winner\n" + _P1).checkpoint
    assert winner != rig.checkpoint
    lease_v2 = AgyConversationStore.lease_v2
    tokens: list[str] = []

    def capture_lease(self: AgyConversationStore, key: _Key, expected_version: int, lease_token: str) -> int | None:
        version = lease_v2(self, key, expected_version, lease_token)
        if version is not None:
            tokens.append(lease_token)
        return version

    def win(_: ResumeAttempt) -> None:
        (token,) = tokens
        assert rig.store.release_v2(rig.key, token)
        assert lease_v2(rig.store, rig.key, 1, "winner") is not None
        assert rig.store.ack_v2(rig.key, winner, expected_version=1, lease_token="winner")[0]

    monkeypatch.setattr(AgyConversationStore, "lease_v2", capture_lease)
    with pytest.raises(ResumeV2ConflictError) as caught:
        _run(rig.resume, _P2, "op-race", win)
    _assert_reset(caught.value, TerminalOutcomeCode.RESUME_CONFLICT)
    assert rig.store.peek_v2(rig.key) == (winner, 2)
    _assert_ledger(rig, "op-race", OperationPhase.TERMINAL, TerminalOutcomeCode.RESUME_CONFLICT)

@pytest.mark.parametrize("error_type", [ResumeCidMismatch, BrokenPipeError])
def test_stream_abort_never_replays(rig: _Rig, error_type: type[Exception]) -> None:
    calls: list[ResumeAttempt] = []

    def abort(attempt: ResumeAttempt) -> None:
        calls.append(attempt)
        raise error_type("boom")

    with pytest.raises(SubmissionUnknownError) as caught:
        _run(rig.resume, _P2, "op-abort", abort)
    assert caught.value.outcome.http_status == 502
    assert caught.value.outcome.retryable is False
    assert len(calls) == 1
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    _assert_ledger(rig, "op-abort", OperationPhase.SUBMISSION_UNKNOWN, TerminalOutcomeCode.SUBMISSION_UNKNOWN)
    assert rig.store.lease_v2(rig.key, 1, "after-abort") is not None

def test_flag_off_inflight_skips_ack_and_preserves_checkpoint(rig: _Rig) -> None:
    def disable(_: ResumeAttempt) -> None:
        rig.v2_on["v"] = False

    _run(rig.resume, _P2, "op-off-inflight", disable)
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.store.lease_v2(rig.key, 1, "free") is not None

class _Handler:
    _headers_already_sent = False
    _operation_id = "op-rf-1"

    def __init__(self, phase: OperationPhase | str | None, via_attempt: bool) -> None:
        self.sent: list[tuple[int, dict[str, object]]] = []
        state = AttemptState(phase=AttemptPhase.CONNECTING, committed=False)
        self._transport_attempt = SimpleNamespace(
            state=state, ledger_phase=phase if via_attempt else None
        )
        if not via_attempt:
            self._op_ledger_phase = phase

    def _send(self, code: int, payload: dict[str, object]) -> None:
        self.sent.append((code, payload))

@dataclass
class _Lease:
    failure: BaseException | None = None

    def record_failure(self, exc: BaseException) -> None:
        self.failure = exc

@pytest.mark.parametrize("via_attempt", [True, False])
@pytest.mark.parametrize(("phase", "code"), [
    (None, None), (OperationPhase.ADMITTED, None), (OperationPhase.QUEUED, None),
    (OperationPhase.RESERVED, "submission_unknown"), (OperationPhase.DISPATCHED, "submission_unknown"),
    (OperationPhase.SUBMISSION_UNKNOWN, "submission_unknown"), ("UNKNOWN_BAD_PHASE", "submission_unknown"),
    (OperationPhase.TERMINAL, "turn_failed"),
])
def test_resident_failover_boundary(via_attempt: bool, phase: OperationPhase | str | None, code: str | None) -> None:
    handler = _Handler(phase, via_attempt)
    lease = _Lease()
    resp = TurnErrorResponse(
        503, "upstream_error", "resident_unavailable", "boom",
        'data: {"error":{"message":"boom"}}\n\ndata: [DONE]\n\n',
        {"error": {"message": "boom", "type": "upstream_error", "code": "resident_unavailable"}},
    )
    exc = ResidentTurnError(resp)
    assert failover.get_ledger_phase(handler) == phase
    assert failover.is_precommit(handler, live_sent=0) is (code is None)
    if code is None:
        with pytest.raises(RouteRefusal):
            failover.maybe_raise_sse_precommit_refusal(handler, lease, exc, live_sent=0, log_fn=lambda _: None)
        with pytest.raises(RouteRefusal):
            failover.handle_json_resident_error(handler, lease, exc, lambda _: None)
        assert handler.sent == []
        return
    assert failover.maybe_raise_sse_precommit_refusal(handler, lease, exc, live_sent=0, log_fn=lambda _: None) is None
    failover.handle_json_resident_error(handler, lease, exc, lambda _: None)
    ((status, payload),) = handler.sent
    assert (status, payload["code"]) == (502, code)
    if code == "submission_unknown":
        assert payload["retryable"] is False

def test_off_restart_zero_side_effect_and_dual_read(rig: _Rig, tmp_path: Path) -> None:
    path = tmp_path / "off.sqlite3"
    rig.v2_on["v"] = False
    _run(rig.resume, _P1, "op-off")
    _run(_off_resume(rig.store, path), _P1, "op-restart")
    assert not path.exists()
    assert rig.store.claim(rig.key, rig.checkpoint) is not None
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    done = parse_turn_record({"schema_version": "agy-turn/1", "reason": "done"})
    reset = parse_turn_record({"schema_version": "agy-turn/1", "reason": "resume_conflict_reset_cold"})
    assert (done.schema_version, done.code, done.http_status) == ("agy-turn/1", TerminalOutcomeCode.COMPLETED, 200)
    assert (reset.code, reset.http_status, reset.headers_dict()["X-Resume-Reset"]) == (
        TerminalOutcomeCode.PROMPT_REWRITTEN, 409, "cold",
    )

def test_injected_enabled_skips_v2_config_open(monkeypatch: pytest.MonkeyPatch) -> None:
    original_open = os.open
    opened: list[str] = []

    def observe_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int,
        mode: int = 0o777, *, dir_fd: int | None = None,
    ) -> int:
        opened.append(Path(os.fsdecode(path)).name)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", observe_open)
    _run(AgyTurnResume(AgyConversationStore(), enabled=lambda: True), "prompt", "op-config")
    assert "dynamic_config.json" not in opened
def test_ledger_blocked_does_not_leak_lease(rig: _Rig) -> None:
    with pytest.raises(LedgerBlockedError):
        _run(rig.resume, _P2, "op-t1")
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.store.lease_v2(rig.key, 1, "free") is not None
    assert _run(AgyTurnResume(AgyConversationStore(max_entries=1), enabled=lambda: True, v2_enabled=lambda: True, ledger_v2=rig.ledger), "hello", "").rc == 0 and rig.ledger.get_record("") is None
