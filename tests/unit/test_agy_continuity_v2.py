from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from adapters import agy_turn_resume as turns
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeLineGuard
from core import agy_conversation_store as stores, backend_adapter as backend, resident_failover as failover, route_attempts as route, terminal_outcome_v2 as outcomes
from core.agy_resume_policy import map_v2_settle_outcome
from core.operation_ledger_v2 import LedgerDecision, OperationLedgerV2
from core.stdio_resident import turn_error_sse as sse
from core.terminal_outcome_v2 import OperationPhase as Phase, TerminalOutcomeCode as Code
_P1, _DELTA, _CONFLICT = "ORIGINAL_PREFIX\n" + "a" * 310_000, "\n\n[assistant]\ne0\n\n[user]\nu1", (False, "resume_conflict")
_P2 = _P1 + _DELTA
@dataclass(frozen=True)
class _Rig:
    store: stores.AgyConversationStore
    ledger: OperationLedgerV2
    resume: turns.AgyTurnResume
    v2_on: dict[str, bool]
    key: tuple[str, str]
    checkpoint: stores.ConversationRecord
def _request(prompt: str, op_id: str) -> turns.ResumeRequest:
    ident = cast("Any", SimpleNamespace(scoped_session_id="scoped-1", ephemeral=False))
    ctx = backend.TurnContext(model="m", effort="e", prompt=prompt, images=(), emulate_tools=True, resident_identity=ident, owner_hash="owner", conversation_id="", conversation_ephemeral=False)
    return turns.ResumeRequest(ctx=ctx, prompt=prompt, cwd="repo", is_zero_canon=False, operation_id=op_id)
def _result(rc: int = 0) -> backend.TurnResult:
    return backend.TurnResult(state="done", rc=rc, text="e0", usage=backend.Usage(input_tokens=1), err="failed" if rc else "")
def _run(resume: turns.AgyTurnResume, prompt: str, op_id: str, effect: Callable[[turns.ResumeAttempt], None] | None = None, rc: int = 0) -> backend.TurnResult:
    def execute(attempt: turns.ResumeAttempt) -> backend.TurnResult:
        object.__setattr__(attempt, "guard", SimpleNamespace(cid="acked-turn-1", ended_on_result=True, tainted=False))
        if effect is not None:
            effect(attempt)
        return attempt.settle(cast("Any", SimpleNamespace(wait=lambda timeout=None: 0)), _result(rc))
    return resume.run(_request(prompt, op_id), execute=execute)
def _make_rig(path: Path, prompt: str) -> _Rig:
    store, v2_on = stores.AgyConversationStore(), {"v": True}
    ledger = OperationLedgerV2(path, enabled=lambda: True, owner_token="qa")
    resume = turns.AgyTurnResume(store, enabled=lambda: True, v2_enabled=lambda: v2_on["v"], ledger_v2=ledger)
    keys: list[tuple[str, str]] = []
    def capture(attempt: turns.ResumeAttempt) -> None:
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
def _off_resume(path: Path) -> turns.AgyTurnResume:
    ledger = OperationLedgerV2(path, enabled=lambda: False, owner_token="qa")
    return turns.AgyTurnResume(stores.AgyConversationStore(), enabled=lambda: True, v2_enabled=lambda: False, ledger_v2=ledger)
def _assert_ledger(rig: _Rig, op_id: str, phase: Phase, code: Code) -> None:
    record = rig.ledger.get_record(op_id)
    assert record is not None and (record.phase, record.outcome_code, record.submit_count) == (phase, code.value, 1)
def _assert_reset(error: outcomes.ResumeV2ConflictError, code: Code) -> None:
    outcome = error.outcome
    assert (outcome.code, outcome.http_status, outcome.headers_dict()["X-Resume-Reset"]) == (code, 409, "cold")
def _rf_exc() -> sse.ResidentTurnError:
    return sse.ResidentTurnError(sse.TurnErrorResponse(503, "upstream_error", "resident_unavailable", "boom", 'data: {\"error\":{\"message\":\"boom\"}}\n\ndata: [DONE]\n\n', {"error": {"message": "boom", "type": "upstream_error", "code": "resident_unavailable"}}))
def test_legacy_and_v2_namespaces_are_isolated(rig: _Rig, tmp_path: Path) -> None:
    path = tmp_path / "off.sqlite3"
    _run(_off_resume(path), _P1, "op-off")
    assert not path.exists() and rig.store.commit(rig.key, rig.checkpoint, expected_epoch=rig.store.epoch)
    assert rig.store.claim(rig.key, rig.checkpoint) is not None and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.store.commit(rig.key, rig.checkpoint, expected_epoch=rig.store.epoch) and rig.store.clear_v2() == 1 and rig.store.clear() == 1
def test_cas_lease_release_and_matching_update(rig: _Rig) -> None:
    assert rig.store.lease_v2(rig.key, 1, "") is None and rig.store.lease_v2(rig.key, 0, "stale") is None
    assert rig.store.lease_v2(rig.key, 1, "owner") is not None and rig.store.lease_v2(rig.key, 1, "other") is None
    assert all(rig.store.release_v2(k, t) is False for k, t in ((rig.key, "other"), (rig.key, ""), (("missing", "f"), "owner")))
    assert rig.store.release_v2(rig.key, "owner") and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    assert rig.store.lease_v2(rig.key, 1, "other") is not None and rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=1, lease_token="other")[0]
    epoch = rig.store.v2_epoch
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 2) and rig.store.clear_v2() == 1
    assert rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=1, lease_token="other") == _CONFLICT and rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=0, lease_token="", expected_v2_epoch=epoch) == _CONFLICT
@pytest.mark.parametrize("elapsed", [0, 10**9], ids=["lru", "ttl"])
def test_leased_checkpoint_survives_ttl_and_lru(rig: _Rig, monkeypatch: pytest.MonkeyPatch, elapsed: int) -> None:
    clock = Mock(return_value=1.0)
    clock.monotonic = clock.time = clock
    for name in ("monotonic", "time"):
        monkeypatch.setattr(stores, name, clock, raising=False)
    store = stores.AgyConversationStore(max_entries=1)
    assert store.ack_v2(rig.key, rig.checkpoint, expected_version=0, lease_token="")[0] and store.lease_v2(rig.key, 1, "owner") is not None
    clock.return_value = 1.0 + elapsed
    assert store.peek_v2(rig.key) == (rig.checkpoint, 1) and store.ack_v2(("b", "f"), rig.checkpoint, expected_version=0, lease_token="") == _CONFLICT
    assert store.release_v2(rig.key, "owner") and store.ack_v2(("b", "f"), rig.checkpoint, expected_version=0, lease_token="")[0]
    assert store.size_v2() == 1 and store.peek_v2(rig.key) is None
@pytest.mark.parametrize(("version", "token"), [(0, "owner"), (1, "other"), (1, "")])
def test_stale_writer_preserves_checkpoint(rig: _Rig, version: int, token: str) -> None:
    assert rig.store.lease_v2(rig.key, 1, "owner") is not None
    assert rig.store.ack_v2(rig.key, rig.checkpoint, expected_version=version, lease_token=token) == _CONFLICT and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
def test_peek_v2_snapshot_hit_and_miss(rig: _Rig) -> None:
    assert rig.store.peek_v2_snapshot(rig.key) == (rig.checkpoint, 1, rig.store.v2_epoch)
    assert rig.store.peek_v2_snapshot(("missing", "f")) == (None, 0, rig.store.v2_epoch)
def test_turn_failed_preserves_acked_checkpoint(rig: _Rig) -> None:
    def check_resume(attempt: turns.ResumeAttempt) -> None:
        record = rig.ledger.get_record("op-failed")
        assert record is not None and record.phase is Phase.DISPATCHED
        assert (attempt.is_resume, attempt.ctx.conversation_id, attempt.prompt) == (True, "acked-turn-1", _DELTA)
    assert _run(rig.resume, _P2, "op-failed", check_resume, rc=1).rc == 1 and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1)
    _assert_ledger(rig, "op-failed", Phase.TERMINAL, Code.TURN_FAILED)
def test_rewritten_prefix_never_replays_full_prompt(rig: _Rig) -> None:
    calls: list[turns.ResumeAttempt] = []
    with pytest.raises(outcomes.ResumeV2ConflictError) as caught:
        _run(rig.resume, _P2.replace("ORIGINAL_PREFIX", "REWRITTEN_PREFIX", 1), "op-rewritten", calls.append)
    _assert_reset(caught.value, Code.PROMPT_REWRITTEN)
    assert calls == [] and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and rig.ledger.get_record("op-rewritten") is None
def test_settle_conflict_keeps_winner_without_submission_unknown(rig: _Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    winner = _make_rig(tmp_path / "winner.sqlite3", "winner\n" + _P1).checkpoint
    assert winner != rig.checkpoint
    ack = stores.AgyConversationStore.ack_v2
    def racing_ack(store: stores.AgyConversationStore, key: tuple[str, str], rec: stores.ConversationRecord, **kwargs: Any) -> tuple[bool, str | None]:
        assert store.release_v2(key, kwargs["lease_token"]) and store.lease_v2(key, 1, "winner") is not None
        assert ack(store, key, winner, expected_version=1, lease_token="winner")[0]
        return ack(store, key, rec, **kwargs)
    monkeypatch.setattr(stores.AgyConversationStore, "ack_v2", racing_ack)
    with pytest.raises(outcomes.ResumeV2ConflictError) as caught:
        _run(rig.resume, _P2, "op-race")
    _assert_reset(caught.value, Code.RESUME_CONFLICT)
    assert rig.store.peek_v2(rig.key) == (winner, 2)
    _assert_ledger(rig, "op-race", Phase.TERMINAL, Code.RESUME_CONFLICT)
@pytest.mark.parametrize("error_type", [ResumeCidMismatch, BrokenPipeError])
def test_stream_abort_never_replays(rig: _Rig, error_type: type[Exception]) -> None:
    calls: list[turns.ResumeAttempt] = []
    def abort(attempt: turns.ResumeAttempt) -> None:
        calls.append(attempt)
        raise error_type("boom")
    with pytest.raises(outcomes.SubmissionUnknownError) as caught:
        _run(rig.resume, _P2, "op-abort", abort)
    outcome = caught.value.outcome
    assert (outcome.http_status, outcome.retryable, len(calls)) == (502, False, 1)
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and rig.store.lease_v2(rig.key, 1, "after-abort") is not None
    _assert_ledger(rig, "op-abort", Phase.SUBMISSION_UNKNOWN, Code.SUBMISSION_UNKNOWN)
def test_flag_off_inflight_skips_ack_and_preserves_checkpoint(rig: _Rig) -> None:
    def disable(_: turns.ResumeAttempt) -> None:
        rig.v2_on["v"] = False
    _run(rig.resume, _P2, "op-off-inflight", disable)
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and rig.store.lease_v2(rig.key, 1, "free") is not None
    _assert_ledger(rig, "op-off-inflight", Phase.TERMINAL, Code.COMPLETED)
def test_inflight_cold_turn_toggle_bumps_epoch_and_conflicts(tmp_path: Path) -> None:
    store, v2_on = stores.AgyConversationStore(), {"v": True}
    resume = turns.AgyTurnResume(store, enabled=lambda: True, v2_enabled=lambda: v2_on["v"], ledger_v2=OperationLedgerV2(tmp_path / "cold.sqlite3", enabled=lambda: True, owner_token="qa"))
    assert store.size_v2() == 0
    def toggle(_: turns.ResumeAttempt) -> None:
        v2_on["v"] = False
        _run(resume, _P1, "op-dummy-off")
        v2_on["v"] = True
    with pytest.raises(outcomes.ResumeV2ConflictError) as caught:
        _run(resume, _P1, "op-cold-race", toggle)
    _assert_reset(caught.value, Code.RESUME_CONFLICT)
    assert store.size_v2() == 0
@pytest.mark.parametrize(("rc", "ended", "phase", "code"), [(0, True, Phase.SUBMISSION_UNKNOWN, Code.SUBMISSION_UNKNOWN), (0, False, Phase.TERMINAL, Code.TURN_FAILED), (1, None, Phase.TERMINAL, Code.TURN_FAILED)])
def test_execute_without_settle_releases_lease_and_closes_ledger(rig: _Rig, rc: int, ended: bool | None, phase: Phase, code: Code) -> None:
    def execute(attempt: turns.ResumeAttempt) -> backend.TurnResult:
        if ended is not None:
            object.__setattr__(attempt, "guard", SimpleNamespace(cid="acked-turn-1", ended_on_result=ended, tainted=False))
        return _result(rc)
    assert rig.resume.run(_request(_P2, "op-unsettled"), execute=execute).rc == rc and rig.store.lease_v2(rig.key, 1, "free") is not None
    _assert_ledger(rig, "op-unsettled", phase, code)
@pytest.mark.parametrize("action", ["begin_drain", "close", "off"])
def test_drain_close_and_off_switchback_clear_v2(rig: _Rig, action: str) -> None:
    if action == "off":
        rig.v2_on["v"] = False
        _run(rig.resume, _P1, "op-off")
        assert rig.store.size_v2() == 0
        rig.v2_on["v"] = True
        _run(rig.resume, _P1, "op-back-on")
        assert rig.store.size_v2() == 1
    else:
        getattr(rig.resume, action)()
        assert rig.store.size_v2() == 0
def test_sync_config_clears_legacy_and_v2(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    assert rig.store.commit(rig.key, rig.checkpoint, expected_epoch=rig.store.epoch) and rig.store.size() == 1 and rig.store.size_v2() == 1
    monkeypatch.setattr(turns, "sync_resume_config_digests", lambda *_a, **_kw: (True, "sha-new", "v2-new"))
    rig.resume._sync_config(True)  # pyright: ignore[reportPrivateUsage]
    assert rig.store.size() == 0 and rig.store.size_v2() == 0
def test_ledger_guards_targetless_legacy_and_missing_op_id(rig: _Rig, tmp_path: Path) -> None:
    request = _request(_P2, "")
    with pytest.raises(outcomes.LedgerBlockedError):
        rig.resume.run(request, execute=lambda _: _result())
    ctx = request.ctx
    for op_id, bypass in (("op-img", replace(ctx, images=(cast("Any", object()),))), ("op-no-tools", replace(ctx, emulate_tools=False)), ("op-ephemeral", replace(ctx, conversation_ephemeral=True)), ("op-no-identity", replace(ctx, resident_identity=None))):
        assert rig.resume.run(replace(request, ctx=bypass, operation_id=op_id), execute=lambda _: _result()).rc == 0
        _assert_ledger(rig, op_id, Phase.TERMINAL, Code.COMPLETED)
    rig.v2_on["v"] = False
    _run(rig.resume, _P1, "op-leg-led")
    _assert_ledger(rig, "op-leg-led", Phase.TERMINAL, Code.COMPLETED)
    path = tmp_path / "zero.sqlite3"
    zero = turns.AgyTurnResume(stores.AgyConversationStore(), enabled=lambda: True, v2_enabled=lambda: True, ledger_v2=OperationLedgerV2(path, enabled=lambda: True, owner_token="qa"))
    assert all(zero.run(replace(request, is_zero_canon=True, operation_id=op_id), execute=lambda _: _result()).rc == 0 for op_id in ("", "op-zero")) and not path.exists()
def test_dispatch_cas_false_blocks_execute(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[turns.ResumeAttempt] = []
    monkeypatch.setattr(OperationLedgerV2, "mark_dispatched", lambda *_args, **_kwargs: False)
    with pytest.raises(outcomes.SubmissionUnknownError):
        _run(rig.resume, _P2, "op-dispatch", calls.append)
    assert calls == []
def test_reserve_disabled_drops_ledger_and_skips_dispatch(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[turns.ResumeAttempt] = []
    dispatched = Mock(return_value=True)
    monkeypatch.setattr(OperationLedgerV2, "reserve", lambda *_a, **_kw: LedgerDecision(True, None, None, 0, "disabled"))
    monkeypatch.setattr(OperationLedgerV2, "mark_dispatched", dispatched)
    assert _run(rig.resume, _P2, "op-disabled", calls.append).rc == 0 and len(calls) == 1
    dispatched.assert_not_called()
@pytest.mark.parametrize("via_attempt", [True, False])
@pytest.mark.parametrize(("phase", "code"), [(None, None), (Phase.ADMITTED, None), (Phase.QUEUED, None), (Phase.RESERVED, "submission_unknown"), (Phase.DISPATCHED, "submission_unknown"), (Phase.SUBMISSION_UNKNOWN, "submission_unknown"), ("UNKNOWN_BAD_PHASE", "submission_unknown"), (Phase.TERMINAL, "turn_failed")])
def test_resident_failover_boundary_and_persist(via_attempt: bool, phase: Phase | str | None, code: str | None) -> None:
    state = route.AttemptState(phase=route.AttemptPhase.CONNECTING, committed=False)
    handler = SimpleNamespace(_headers_already_sent=False, _operation_id="op-rf-1", _send=Mock(), _transport_attempt=SimpleNamespace(state=state, ledger_phase=phase if via_attempt else None))
    if not via_attempt:
        handler._op_ledger_phase = phase
    lease, exc = SimpleNamespace(record_failure=Mock()), _rf_exc()
    assert failover.get_ledger_phase(handler) == phase
    assert failover.is_precommit(handler, live_sent=0) is (code is None)
    if code is None:
        with pytest.raises(route.RouteRefusal):
            failover.maybe_raise_sse_precommit_refusal(handler, lease, exc, live_sent=0, log_fn=lambda _: None)
        with pytest.raises(route.RouteRefusal):
            failover.handle_json_resident_error(handler, lease, exc, lambda _: None)
        handler._send.assert_not_called()
        return
    assert failover.maybe_raise_sse_precommit_refusal(handler, lease, exc, live_sent=0, log_fn=lambda _: None) is None
    failover.handle_json_resident_error(handler, lease, exc, lambda _: None)
    ((status, payload),) = [call.args for call in handler._send.call_args_list]
    assert (status, payload["code"]) == (502, code)
    if code == "submission_unknown":
        assert payload["retryable"] is False
    if phase in (Phase.RESERVED, Phase.TERMINAL):
        ledger = handler._op_ledger_v2 = Mock(spec=OperationLedgerV2)
        ledger.mark_submission_unknown.return_value = ledger.mark_terminal.return_value = True
        outcome = cast("Any", SimpleNamespace(code=Code(code), operation_id="op-rf-1"))
        assert failover.persist_post_reserved_outcome(handler, outcome)
        if phase == Phase.RESERVED:
            ledger.mark_submission_unknown.assert_called_once_with("op-rf-1")
        else:
            ledger.mark_terminal.assert_called_once_with("op-rf-1", Code.TURN_FAILED)
def test_resident_failover_sink_false_downgrades_terminal() -> None:
    attempt = SimpleNamespace(state=route.AttemptState(phase=route.AttemptPhase.CONNECTING, committed=False), ledger_phase=Phase.TERMINAL)
    handler = SimpleNamespace(_headers_already_sent=False, _operation_id="op-rf-sink", _send=Mock(), _op_ledger_phase=Phase.TERMINAL, _op_ledger_sink=Mock(return_value=False), _transport_attempt=attempt)
    outcome = cast("Any", SimpleNamespace(code=Code.TURN_FAILED, operation_id="op-rf-sink"))
    assert failover.persist_post_reserved_outcome(handler, outcome) is False
    failover.handle_json_resident_error(handler, SimpleNamespace(record_failure=Mock()), _rf_exc(), lambda _: None)
    ((status, payload),) = [call.args for call in handler._send.call_args_list]
    assert (status, payload["code"], payload["retryable"]) == (502, "submission_unknown", False)
def test_off_restart_zero_side_effect_and_dual_read(tmp_path: Path) -> None:
    path = tmp_path / "off.sqlite3"
    assert _run(_off_resume(path), _P1, "op-off").rc == 0 and _run(_off_resume(path), _P1, "op-restart").rc == 0 and not path.exists()
    done, reset = outcomes.parse_turn_record({"schema_version": "agy-turn/1", "reason": "done"}), outcomes.parse_turn_record({"schema_version": "agy-turn/1", "reason": "resume_conflict_reset_cold"})
    assert (done.schema_version, done.code, done.http_status, reset.code, reset.http_status, reset.headers_dict()["X-Resume-Reset"]) == ("agy-turn/1", Code.COMPLETED, 200, Code.PROMPT_REWRITTEN, 409, "cold")
    assert all(map_v2_settle_outcome(r) == c for r, c in (("resume_conflict", Code.RESUME_CONFLICT), ("submission_unknown", Code.SUBMISSION_UNKNOWN), ("flag_off_inflight", Code.COMPLETED)))
def test_injected_enabled_skips_v2_config_open(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = Mock(wraps=os.open)
    monkeypatch.setattr(os, "open", opened)
    _run(turns.AgyTurnResume(stores.AgyConversationStore(), enabled=lambda: True), "prompt", "op-config")
    assert all(Path(os.fsdecode(call.args[0] if call.args else call.kwargs["path"])).name != "dynamic_config.json" for call in opened.call_args_list)
def test_ledger_blocked_does_not_leak_lease(rig: _Rig) -> None:
    with pytest.raises(outcomes.LedgerBlockedError):
        _run(rig.resume, _P2, "op-t1")
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and rig.store.lease_v2(rig.key, 1, "free") is not None
def test_completed_op_live_replay_raises_already_completed(rig: _Rig) -> None:
    with pytest.raises(outcomes.LedgerAlreadyCompletedError):
        _run(rig.resume, _P1, "op-t1")
    assert rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and rig.store.lease_v2(rig.key, 1, "free") is not None
def test_legacy_resume_guard_rejected_closes_turn_failed(rig: _Rig) -> None:
    rig.v2_on["v"] = False
    rig.resume._sync_config(True)  # pyright: ignore[reportPrivateUsage]
    assert rig.store.commit(rig.key, rig.checkpoint, expected_epoch=rig.store.epoch)
    def execute(attempt: turns.ResumeAttempt) -> backend.TurnResult:
        guard = attempt.guard
        assert attempt.is_resume and isinstance(guard, ResumeLineGuard) and bool(getattr(guard, "_enabled", False)) and not guard.ended_on_result
        return _result(0)
    assert rig.resume.run(_request(_P2, "op-leg-guard"), execute=execute).rc == 0
    _assert_ledger(rig, "op-leg-guard", Phase.TERMINAL, Code.TURN_FAILED)
def test_deferred_prepare_conflict_closes_reserved_row(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[turns.ResumeAttempt] = []
    owner: Any = next(o for o in (turns, turns.AgyTurnResume, OperationLedgerV2) if hasattr(o, "_live_operation"))
    monkeypatch.setattr(owner, "_live_operation", lambda *_a, **_kw: True)
    with pytest.raises(outcomes.ResumeV2ConflictError) as caught:
        _run(rig.resume, _P2.replace("ORIGINAL_PREFIX", "REWRITTEN_PREFIX", 1), "op-ttl-conflict", calls.append)
    _assert_reset(caught.value, Code.PROMPT_REWRITTEN)
    record = rig.ledger.get_record("op-ttl-conflict")
    assert calls == [] and rig.store.peek_v2(rig.key) == (rig.checkpoint, 1) and record is not None and (record.phase, record.outcome_code) == (Phase.TERMINAL, Code.RESUME_CONFLICT.value)
def test_unsettled_disabled_guard_rc_zero_not_failed(rig: _Rig) -> None:
    def execute(attempt: turns.ResumeAttempt) -> backend.TurnResult:
        object.__setattr__(attempt, "guard", ResumeLineGuard(enabled=False))
        return _result(0)
    assert rig.resume.run(_request(_P2, "op-guard-off"), execute=execute).rc == 0
    _assert_ledger(rig, "op-guard-off", Phase.SUBMISSION_UNKNOWN, Code.SUBMISSION_UNKNOWN)
