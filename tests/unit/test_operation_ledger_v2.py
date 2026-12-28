from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from stat import S_IMODE
from typing import NoReturn

import pytest

import core.operation_ledger_v2 as ledger_mod
from core.operation_ledger_v2 import LedgerDecision, LedgerRecord, LedgerV2Config, OperationLedgerV2, check_v2_pre_dispatch, resolve_ledger_v2_path
from core.terminal_outcome_v2 import OUTCOME_TABLE, RESUME_SCHEMA_V1, RESUME_SCHEMA_V2, LedgerAlreadyCompletedError, LedgerBlockedError, OperationPhase as Phase, ResumeV2ConflictError, SubmissionUnknownError, TerminalOutcomeCode as OutcomeCode, classify_resume_decision_v2, is_failover_allowed_phase, parse_turn_record, resolve_outcome

def _spy_on_io(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    def reject_call(name: str, *_args: object, **_kwargs: object) -> NoReturn:
        calls.append(name)
        raise AssertionError(f"Отключённый журнал вызвал {name}")
    monkeypatch.setattr(sqlite3, "connect", partial(reject_call, "sqlite3.connect"))
    monkeypatch.setattr(os, "open", partial(reject_call, "os.open"))
    return calls

def _assert_blocked(decision: LedgerDecision, code: OutcomeCode, count: int) -> None:
    assert decision.allowed is False and getattr(decision.outcome, "code", decision.outcome) == code and decision.submit_count == count

def _assert_unknown_record(record: LedgerRecord | None) -> None:
    assert record is not None and (record.phase, record.outcome_code, record.submit_count) == (Phase.SUBMISSION_UNKNOWN, "submission_unknown", 1)

def _set_owner(db_path: Path, pid: int, token: str | None = None) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        row = conn.execute("SELECT name FROM sqlite_schema AS s WHERE s.type = 'table' AND EXISTS (SELECT 1 FROM pragma_table_info(s.name) WHERE name = 'owner_pid')").fetchone()
        assert row is not None
        table = str(row[0]).replace('"', '""')
        conn.execute(f'UPDATE "{table}" SET owner_pid = ?', (pid,))
        if token is None:
            return
        cols = {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")')}
        for col in ("owner_token", "owner"):
            if col in cols:
                conn.execute(f'UPDATE "{table}" SET "{col}" = ?', (token,))
                return
        pytest.fail(f"No owner token column in {table}: {sorted(cols)}")

def test_disabled_ledger_performs_no_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "disabled" / "ledger.sqlite3"
    with monkeypatch.context() as patch:
        calls = _spy_on_io(patch)
        ledger = OperationLedgerV2(db_path, enabled=lambda: False)
        ledger.admit_or_reject("op-off", "dig-off")
        assert ledger.reserve("op-off", "dig-off").reason == "disabled" and ledger.mark_dispatched("op-off") is ledger.mark_terminal("op-off", OutcomeCode.TOOL_PARSE_ERROR) is False
        ledger.mark_submission_unknown("op-off")
        assert ledger.recover_on_restart() == ledger.purge_expired(now_ts=100) == 0
        assert ledger.get_record("op-off") is ledger.phase_of("op-off") is None
        assert check_v2_pre_dispatch(None, "op", "d", attempt_index=1).reason == "disabled"
    assert calls == [] and not db_path.parent.exists() and not db_path.exists() and not db_path.with_name(f"{db_path.name}-wal").exists()
    monkeypatch.delenv("BRIDGE_AGY_OP_LEDGER_V2_PATH", raising=False)
    assert "agy-operation-ledger-v2.sqlite3" in str(resolve_ledger_v2_path())
    monkeypatch.setenv("BRIDGE_AGY_OP_LEDGER_V2_PATH", str(db_path))
    assert str(resolve_ledger_v2_path()) == str(db_path)

def test_on_off_restart_leaves_database_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "restart" / "ledger.sqlite3"
    enabled = True
    original = OperationLedgerV2(db_path, enabled=lambda: enabled, owner_token="tok-1")
    decision = original.reserve("op-off", "dig-off")
    assert (decision.allowed, decision.phase, decision.submit_count) == (True, Phase.RESERVED, 1) and db_path.exists()
    before, mtime_ns = {path.name: path.read_bytes() for path in db_path.parent.iterdir()}, db_path.stat().st_mtime_ns
    enabled = False
    with monkeypatch.context() as patch:
        calls = _spy_on_io(patch)
        restarted = OperationLedgerV2(db_path, enabled=lambda: False, owner_token="tok-2")
        for ledger in (original, restarted):
            assert ledger.recover_on_restart() == 0 and ledger.phase_of("op-off") is ledger.get_record("op-off") is None
    assert calls == [] and {path.name: path.read_bytes() for path in db_path.parent.iterdir()} == before and db_path.stat().st_mtime_ns == mtime_ns

@pytest.mark.parametrize(("queue_depth", "active_count"), [(20, 0), (0, 100)])
def test_queue_overflow_prevents_reservation(tmp_path: Path, queue_depth: int, active_count: int) -> None:
    ledger = OperationLedgerV2(tmp_path / "queue" / "ledger.sqlite3", enabled=lambda: True)
    admission = ledger.admit_or_reject("op-queue", "dig-queue", queue_depth=queue_depth, active_count=active_count)
    assert admission.phase == Phase.QUEUED
    _assert_blocked(admission, OutcomeCode.QUEUE_OVERFLOW, 0)
    _assert_blocked(ledger.reserve("op-queue", "dig-queue"), OutcomeCode.QUEUE_OVERFLOW, 0)

def test_zero_queue_admits_only_when_active_slot_is_free(tmp_path: Path) -> None:
    ledger = OperationLedgerV2(tmp_path / "queue.sqlite3", enabled=lambda: True, config=LedgerV2Config(max_active=2, max_queue=0))
    admitted = ledger.admit_or_reject("op-admitted", "d", active_count=0, queue_depth=0)
    assert admitted.allowed is True and admitted.phase is Phase.ADMITTED
    denied = ledger.admit_or_reject("op-denied", "d", active_count=2, queue_depth=0)
    assert denied.allowed is False and denied.outcome is OutcomeCode.QUEUE_OVERFLOW

@pytest.mark.parametrize("recover_first", [True, False], ids=["restart", "reserve"])
def test_restart_does_not_resend_reserved_operation(tmp_path: Path, recover_first: bool) -> None:
    db_path = tmp_path / "crash" / "ledger.sqlite3"
    first = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-1").reserve("op-crash", "dig-1")
    assert first.allowed is True and (first.phase, first.submit_count) == (Phase.RESERVED, 1)
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-2")
    if recover_first:
        assert restarted.recover_on_restart() == 1
        _assert_unknown_record(restarted.get_record("op-crash"))
    replay = restarted.reserve("op-crash", "dig-1")
    assert replay.phase == Phase.SUBMISSION_UNKNOWN
    _assert_blocked(replay, OutcomeCode.SUBMISSION_UNKNOWN, 1)
    _assert_unknown_record(restarted.get_record("op-crash"))

def test_config_bounds_and_invalid_pid(tmp_path: Path) -> None:
    for kwargs in ({"max_active": 0}, {"max_queue": -1}, {"ttl_s": 0}, {"busy_timeout_ms": -1}):
        with pytest.raises(ValueError):
            LedgerV2Config(**kwargs)
    db_path = tmp_path / "invalid-pid" / "ledger.sqlite3"
    assert OperationLedgerV2(db_path, enabled=lambda: True, owner_token="original").reserve("op-z", "d").allowed is True
    _set_owner(db_path, 0)
    assert OperationLedgerV2(db_path, enabled=lambda: True, owner_token="other").recover_on_restart() == 1

@pytest.mark.parametrize("phase", [Phase.RESERVED, Phase.DISPATCHED])
def test_live_owner_blocks_duplicate_and_changed_digest(tmp_path: Path, phase: Phase) -> None:
    db_path = tmp_path / "live" / "ledger.sqlite3"
    ledger = OperationLedgerV2(db_path, enabled=lambda: True)
    assert ledger.reserve("op-shared", "d").allowed is True
    if phase is Phase.DISPATCHED:
        ledger.mark_dispatched("op-shared")
    second = OperationLedgerV2(db_path, enabled=lambda: True)
    assert second.recover_on_restart() == 0 and second.reserve("op-shared", "d").reason == "already_reserved" and OperationLedgerV2(db_path, enabled=lambda: True, owner_token="alien").mark_submission_unknown("op-shared") is False
    repeat = ledger.reserve("op-shared", "d")
    assert (repeat.phase, repeat.reason) == (phase, "already_reserved")
    _assert_blocked(repeat, OutcomeCode.SUBMISSION_UNKNOWN, 1)
    mismatch = ledger.reserve("op-shared", "dig-other")
    assert mismatch.reason == "digest_mismatch"
    _assert_blocked(mismatch, OutcomeCode.RESUME_CONFLICT, 1)
    assert ledger.phase_of("op-shared") == phase

def test_terminal_replays_across_restart_and_pre_dispatch(tmp_path: Path) -> None:
    db_path = tmp_path / "terminal" / "ledger.sqlite3"
    original = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-1")
    assert original.reserve("op-det", "dig-2").allowed is True and original.mark_dispatched("op-det") is True and original.phase_of("op-det") == Phase.DISPATCHED
    original.mark_terminal("op-det", OutcomeCode.TOOL_PARSE_ERROR)
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-2")
    for decision in (original.reserve("op-det", "dig-2"), restarted.reserve("op-det", "dig-2")):
        assert (decision.phase, decision.reason) == (Phase.TERMINAL, "terminal_replay")
        _assert_blocked(decision, OutcomeCode.TOOL_PARSE_ERROR, 1)
    with pytest.raises(LedgerBlockedError) as caught:
        check_v2_pre_dispatch(restarted, "op-det", "dig-2", attempt_index=1)
    assert caught.value.outcome.code == OutcomeCode.TOOL_PARSE_ERROR and (caught.value.outcome.http_status, caught.value.submit_count) == (422, 1) and caught.value.outcome.retryable is False
    assert original.reserve("op-done", "dig-c").allowed is True and original.mark_dispatched("op-done") is True and original.mark_terminal("op-done", OutcomeCode.COMPLETED) is True
    with pytest.raises(LedgerAlreadyCompletedError):
        check_v2_pre_dispatch(restarted, "op-done", "dig-c", attempt_index=1)

@pytest.mark.parametrize("existing_parent", [False, True])
def test_reservation_is_persisted_in_private_wal_database(tmp_path: Path, existing_parent: bool) -> None:
    db_path = tmp_path / "shared_dir" / "ledger.sqlite3"
    if existing_parent:
        db_path.parent.mkdir(mode=0o755)
        db_path.parent.chmod(0o755)
    ledger = OperationLedgerV2(db_path, enabled=lambda: True)
    assert ledger.get_record("missing") is None and not db_path.exists()
    assert ledger.reserve("op-p", "d").allowed is True
    assert db_path.exists() and S_IMODE(db_path.stat().st_mode) == 0o600
    assert S_IMODE(db_path.parent.stat().st_mode) == (0o755 if existing_parent else 0o700)
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert any("'op-p'" in row and "'d'" in row for row in connection.iterdump())
    record = ledger.get_record("op-p")
    assert record is not None and (record.phase, record.submit_count) == (Phase.RESERVED, 1)

def test_ledger_rejects_non_wal_journal_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kwargs: connect(":memory:", isolation_level=None))
    with pytest.raises(RuntimeError):
        OperationLedgerV2(tmp_path / "no-wal.sqlite3", enabled=lambda: True).reserve("op-wal", "d")

def test_ledger_rejects_database_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target.sqlite3"
    target.write_bytes(b"ledger symlink target")
    db_path = tmp_path / "private" / "ledger.sqlite3"
    db_path.parent.mkdir(mode=0o700)
    db_path.symlink_to(target)
    with pytest.raises(OSError):
        OperationLedgerV2(db_path, enabled=lambda: True).reserve("op-link", "dig-link")
    assert db_path.is_symlink() and target.read_bytes() == b"ledger symlink target"
    fifo = db_path.with_name("pipe.sqlite3")
    os.mkfifo(fifo, mode=0o600)
    monkeypatch.setattr(sqlite3, "connect", lambda *_args, **_kwargs: pytest.fail("SQLite received a FIFO"))
    with pytest.raises(OSError):
        OperationLedgerV2(fifo, enabled=lambda: True).reserve("op-p", "d")

@pytest.mark.parametrize(("phase", "expected"), [(None, True), (Phase.ADMITTED, True), (Phase.QUEUED, True), (Phase.RESERVED, False), (Phase.DISPATCHED, False), (Phase.TERMINAL, False), (Phase.SUBMISSION_UNKNOWN, False), ("UNKNOWN_X", False)])
def test_failover_phase_contract(phase: Phase | str | None, expected: bool) -> None:
    assert is_failover_allowed_phase(phase) is expected

def test_terminal_outcome_table_contract() -> None:
    for code, outcome in OUTCOME_TABLE.items():
        if code != OutcomeCode.COMPLETED:
            assert outcome.http_status != 200 and outcome.auto_resend is False, code
    for code in (OutcomeCode.RESUME_CONFLICT, OutcomeCode.PROMPT_REWRITTEN):
        assert (OUTCOME_TABLE[code].http_status, OUTCOME_TABLE[code].reset_header) == (409, "cold") and OUTCOME_TABLE[code].preserve_acked_checkpoint is True

@pytest.mark.parametrize(("schema", "raw_code", "expected"), [(None, "done", OutcomeCode.COMPLETED), (RESUME_SCHEMA_V1, "resume_conflict_reset_cold", OutcomeCode.PROMPT_REWRITTEN), (RESUME_SCHEMA_V1, "tool_call_parse_error", OutcomeCode.TOOL_PARSE_ERROR), (RESUME_SCHEMA_V1, "unknown_outcome", OutcomeCode.TURN_FAILED), (RESUME_SCHEMA_V2, OutcomeCode.PROMPT_REWRITTEN.value, OutcomeCode.PROMPT_REWRITTEN), (RESUME_SCHEMA_V2, OutcomeCode.TOOL_PARSE_ERROR.value, OutcomeCode.TOOL_PARSE_ERROR), (RESUME_SCHEMA_V2, OutcomeCode.COMPLETED.value, OutcomeCode.COMPLETED), (RESUME_SCHEMA_V2, "unknown_outcome", OutcomeCode.TURN_FAILED)])
def test_parse_turn_record_dual_read(schema: str | None, raw_code: str, expected: OutcomeCode) -> None:
    payload: dict[str, object] = {"outcome_code": raw_code, "outcome": raw_code}
    if schema is not None:
        payload["schema_version"] = schema
    if schema == RESUME_SCHEMA_V2:
        payload["terminal_outcome"] = {"code": raw_code}
    else:
        payload.update(reason=raw_code, status=raw_code)
    outcome = parse_turn_record(payload)
    assert outcome.code == expected
    if expected == OutcomeCode.PROMPT_REWRITTEN:
        assert outcome.headers_dict()["X-Resume-Reset"] == "cold"
    if expected == OutcomeCode.TURN_FAILED:
        assert outcome.http_status == 502 and outcome.retryable is False

def test_error_outcome_rejects_http_200() -> None:
    with pytest.raises(ValueError):
        replace(resolve_outcome(OutcomeCode.TOOL_PARSE_ERROR), http_status=200)
    error = resolve_outcome(OutcomeCode.TURN_FAILED).to_wire_dict()["error"]
    assert isinstance(error, dict) and error["message"] == "turn_failed"
    assert classify_resume_decision_v2("echo_mismatch", has_acked_checkpoint=True) is OutcomeCode.RESUME_CONFLICT and classify_resume_decision_v2("echo_mismatch", has_acked_checkpoint=False) is None and classify_resume_decision_v2("claim_lost", has_acked_checkpoint=False) is OutcomeCode.RESUME_CONFLICT
    assert parse_turn_record({"outcome_code": 123}).code is OutcomeCode.TURN_FAILED and parse_turn_record({"outcome_code": "tool_parse_error"}).code is OutcomeCode.TOOL_PARSE_ERROR
    assert str(ResumeV2ConflictError(resolve_outcome(OutcomeCode.RESUME_CONFLICT))) == "resume_conflict" and str(SubmissionUnknownError(resolve_outcome(OutcomeCode.SUBMISSION_UNKNOWN))) == "submission_unknown" and str(LedgerBlockedError(resolve_outcome(OutcomeCode.QUEUE_OVERFLOW), 0)) == "queue_overflow"

def test_purge_expired_keeps_unexpired_record(tmp_path: Path) -> None:
    db_path = tmp_path / "expiry" / "ledger.sqlite3"
    short, long = OperationLedgerV2(db_path, config=LedgerV2Config(ttl_s=60), enabled=lambda: True), OperationLedgerV2(db_path, config=LedgerV2Config(ttl_s=3600), enabled=lambda: True)
    for ledger, op_id in ((short, "expired"), (long, "fresh")):
        assert ledger.reserve(op_id, "dig-expiry").allowed is True and ledger.mark_dispatched(op_id) is True and ledger.mark_terminal(op_id, OutcomeCode.COMPLETED) is True
    assert long.purge_expired(now_ts=int(time.time()) + 300) == 1 and long.get_record("expired") is None
    fresh = long.get_record("fresh")
    assert fresh is not None and (fresh.phase, fresh.submit_count) == (Phase.TERMINAL, 1)

@pytest.mark.parametrize("phase", [Phase.RESERVED, Phase.DISPATCHED])
def test_expired_active_record_survives_purge_and_preserves_submit_count(tmp_path: Path, phase: Phase, monkeypatch: pytest.MonkeyPatch) -> None:
    enabled = True
    ledger = OperationLedgerV2(tmp_path / "active.sqlite3", config=LedgerV2Config(ttl_s=1), enabled=lambda: enabled)
    assert ledger.reserve("op-act", "d").allowed is True
    if phase is Phase.DISPATCHED:
        ledger.mark_dispatched("op-act")
    assert ledger.phase_of("op-act") == phase and ledger.purge_expired(now_ts=int(time.time() + 9999)) == 0
    record = ledger.get_record("op-act")
    assert record is not None and (record.phase, record.submit_count) == (phase, 1)
    ledger.mark_submission_unknown("op-act")
    _assert_unknown_record(ledger.get_record("op-act"))
    assert ledger.purge_expired(now_ts=int(time.time() + 999999)) == 1
    enabled = False
    with monkeypatch.context() as patch:
        calls = _spy_on_io(patch)
        assert ledger.mark_terminal("op-act", OutcomeCode.COMPLETED) is False and calls == []

def test_submission_unknown_idempotency_and_same_owner_terminal(tmp_path: Path) -> None:
    db_path = tmp_path / "unknown" / "ledger.sqlite3"
    owner, foreign = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-own"), OperationLedgerV2(db_path, enabled=lambda: True, owner_token="other")
    assert owner.reserve("op-u", "d").allowed is True and owner.mark_dispatched("op-u") is True and owner.mark_submission_unknown("op-u") is True and owner.mark_submission_unknown("op-u") is True
    _assert_unknown_record(owner.get_record("op-u"))
    assert foreign.mark_terminal("op-u", OutcomeCode.COMPLETED) is False
    _assert_unknown_record(owner.get_record("op-u"))
    assert owner.mark_terminal("op-u", OutcomeCode.TURN_FAILED) is True
    rec = owner.get_record("op-u")
    assert rec is not None and (rec.phase, rec.outcome_code) == (Phase.TERMINAL, OutcomeCode.TURN_FAILED.value)

def test_off_finalizes_owned_row_and_expected_digest_guard(tmp_path: Path) -> None:
    enabled = True
    ledger = OperationLedgerV2(tmp_path / "r3b6" / "ledger.sqlite3", enabled=lambda: enabled, owner_token="tok-f")
    assert ledger.reserve("op-dig", "dig-a").allowed is True
    assert ledger.mark_dispatched("op-dig", expected_digest="dig-wrong") is False and ledger.phase_of("op-dig") == Phase.RESERVED
    assert ledger.mark_dispatched("op-dig", expected_digest="dig-a") is True and ledger.mark_dispatched("op-dig", expected_digest="dig-a") is False and ledger.phase_of("op-dig") == Phase.DISPATCHED
    assert ledger.reserve("op-flip", "d").allowed is True
    enabled = False
    assert ledger.reserve("op-new", "d").reason == "disabled" and ledger.mark_terminal("op-flip", OutcomeCode.COMPLETED) is True
    enabled = True
    rec = ledger.get_record("op-flip")
    assert rec is not None and (rec.phase, rec.outcome_code) == (Phase.TERMINAL, OutcomeCode.COMPLETED.value)

def test_pid_reuse_lockfile_recovery_and_after_fork(tmp_path: Path) -> None:
    db_path, pid = tmp_path / "pid-reuse" / "ledger.sqlite3", os.getppid()
    seed = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-seed")
    assert seed.reserve("op-reuse", "d").allowed is True and seed.reserve("op-reuse-2", "d").allowed is True
    _set_owner(db_path, pid, f"{pid}:deadbeef")
    lock_path = db_path.parent / f".{db_path.name}.owner-{pid}-deadbeef.lock"
    lock_path.touch(mode=0o600)
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-new")
    assert restarted.recover_on_restart() == 2 and not lock_path.exists()
    _assert_unknown_record(restarted.get_record("op-reuse"))
    _assert_unknown_record(restarted.get_record("op-reuse-2"))
    assert seed.reserve("op-missing-lock", "d").allowed is True
    _set_owner(db_path, pid, f"{pid}:cafebabe")
    assert restarted.recover_on_restart() == 1
    _assert_unknown_record(restarted.get_record("op-missing-lock"))
    before = ledger_mod._current_proc_owner()
    ledger_mod._before_fork()
    ledger_mod._after_parent()
    assert ledger_mod._current_proc_owner() == before
    ledger_mod._after_fork()
    after = ledger_mod._current_proc_owner()
    assert before and after and str(os.getpid()) in str(after) and after == ledger_mod._current_proc_owner()
