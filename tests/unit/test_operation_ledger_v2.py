from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from functools import partial
from inspect import signature
from pathlib import Path
from stat import S_IMODE
from typing import NoReturn

import pytest
from core.operation_ledger_v2 import (
    LedgerDecision, LedgerRecord, LedgerV2Config, OperationLedgerV2, check_v2_pre_dispatch,
)
from core.terminal_outcome_v2 import (OUTCOME_TABLE, RESUME_SCHEMA_V1, RESUME_SCHEMA_V2, LedgerBlockedError,
    OperationPhase as Phase, ResumeV2ConflictError, SubmissionUnknownError, TerminalOutcomeCode as OutcomeCode,
    classify_resume_decision_v2, is_failover_allowed_phase, parse_turn_record, resolve_outcome)

def _spy_on_io(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def reject_call(name: str, *_args: object, **_kwargs: object) -> NoReturn:
        calls.append(name)
        raise AssertionError(f"Отключённый журнал вызвал {name}")

    monkeypatch.setattr(sqlite3, "connect", partial(reject_call, "sqlite3.connect"))
    monkeypatch.setattr(os, "open", partial(reject_call, "os.open"))
    return calls

def _assert_blocked(decision: LedgerDecision, code: OutcomeCode, count: int) -> None:
    assert decision.allowed is False
    assert getattr(decision.outcome, "code", decision.outcome) == code
    assert decision.submit_count == count

def _assert_unknown_record(record: LedgerRecord | None) -> None:
    assert record is not None
    assert record.phase == Phase.SUBMISSION_UNKNOWN
    assert (record.outcome_code, record.submit_count) == ("submission_unknown", 1)

def test_disabled_ledger_performs_no_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "disabled" / "ledger.sqlite3"
    with monkeypatch.context() as patch:
        calls = _spy_on_io(patch)
        ledger = OperationLedgerV2(db_path, enabled=lambda: False)
        ledger.admit_or_reject("op-off", "dig-off")
        assert ledger.reserve("op-off", "dig-off").reason == "disabled"
        assert ledger.mark_dispatched("op-off") is False
        assert ledger.mark_terminal("op-off", OutcomeCode.TOOL_PARSE_ERROR) is False
        ledger.mark_submission_unknown("op-off")
        assert ledger.recover_on_restart() == 0
        assert ledger.get_record("op-off") is None
        assert ledger.phase_of("op-off") is None
        assert ledger.purge_expired(now_ts=100) == 0
    assert calls == []
    assert not db_path.parent.exists() and not db_path.exists()
    assert not db_path.with_name(f"{db_path.name}-wal").exists()

def test_on_off_restart_leaves_database_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "restart" / "ledger.sqlite3"
    enabled = True
    original = OperationLedgerV2(db_path, enabled=lambda: enabled, owner_token="tok-1")
    decision = original.reserve("op-off", "dig-off")
    assert (decision.allowed, decision.phase, decision.submit_count) == (True, Phase.RESERVED, 1)
    assert db_path.exists()
    before = {path.name: path.read_bytes() for path in db_path.parent.iterdir()}
    mtime_ns = db_path.stat().st_mtime_ns
    enabled = False
    with monkeypatch.context() as patch:
        calls = _spy_on_io(patch)
        restarted = OperationLedgerV2(db_path, enabled=lambda: False, owner_token="tok-2")
        for ledger in (original, restarted):
            assert ledger.recover_on_restart() == 0
            assert ledger.phase_of("op-off") is None
            assert ledger.get_record("op-off") is None
    assert calls == []
    assert {path.name: path.read_bytes() for path in db_path.parent.iterdir()} == before
    assert db_path.stat().st_mtime_ns == mtime_ns

@pytest.mark.parametrize(("queue_depth", "active_count"), [(20, 0), (0, 100)])
def test_queue_overflow_prevents_reservation(tmp_path: Path, queue_depth: int, active_count: int) -> None:
    ledger = OperationLedgerV2(tmp_path / "queue" / "ledger.sqlite3", enabled=lambda: True)
    admission = ledger.admit_or_reject(
        "op-queue", "dig-queue", queue_depth=queue_depth, active_count=active_count,
    )
    assert admission.phase == Phase.QUEUED
    _assert_blocked(admission, OutcomeCode.QUEUE_OVERFLOW, 0)
    _assert_blocked(ledger.reserve("op-queue", "dig-queue"), OutcomeCode.QUEUE_OVERFLOW, 0)

@pytest.mark.parametrize("recover_first", [True, False], ids=["restart", "reserve"])
def test_restart_does_not_resend_reserved_operation(tmp_path: Path, recover_first: bool) -> None:
    db_path = tmp_path / "crash" / "ledger.sqlite3"
    original = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-1")
    first = original.reserve("op-crash", "dig-1")
    assert first.allowed is True
    assert (first.phase, first.submit_count) == (Phase.RESERVED, 1)
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-2")
    if recover_first:
        assert restarted.recover_on_restart() == 1
        _assert_unknown_record(restarted.get_record("op-crash"))
    replay = restarted.reserve("op-crash", "dig-1")
    assert replay.phase == Phase.SUBMISSION_UNKNOWN
    _assert_blocked(replay, OutcomeCode.SUBMISSION_UNKNOWN, 1)
    _assert_unknown_record(restarted.get_record("op-crash"))

def test_config_bounds_and_invalid_pid(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        LedgerV2Config(max_active=0)
    with pytest.raises(ValueError):
        LedgerV2Config(max_queue=-1)
    db_path = tmp_path / "invalid-pid" / "ledger.sqlite3"
    original = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="original")
    assert original.reserve("op-z", "d").allowed is True
    with closing(sqlite3.connect(db_path)) as connection, connection:
        row = connection.execute(
            "SELECT name FROM sqlite_schema AS s WHERE s.type = 'table' "
            "AND EXISTS (SELECT 1 FROM pragma_table_info(s.name) WHERE name = 'owner_pid')"
        ).fetchone()
        assert row is not None
        table = str(row[0]).replace('"', '""')
        connection.execute(f'UPDATE "{table}" SET owner_pid = 0')
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="other")
    assert restarted.recover_on_restart() == 1

@pytest.mark.parametrize("phase", [Phase.RESERVED, Phase.DISPATCHED])
def test_live_owner_blocks_duplicate_and_changed_digest(tmp_path: Path, phase: Phase) -> None:
    db_path = tmp_path / "live" / "ledger.sqlite3"
    ledger = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-1")
    assert ledger.reserve("op-live", "dig-1").allowed is True
    if phase == Phase.DISPATCHED:
        ledger.mark_dispatched("op-live")
    repeat = ledger.reserve("op-live", "dig-1")
    assert (repeat.phase, repeat.reason) == (phase, "already_reserved")
    _assert_blocked(repeat, OutcomeCode.SUBMISSION_UNKNOWN, 1)
    mismatch = ledger.reserve("op-live", "dig-other")
    assert mismatch.reason == "digest_mismatch"
    _assert_blocked(mismatch, OutcomeCode.RESUME_CONFLICT, 1)
    assert ledger.phase_of("op-live") == phase

def test_terminal_error_replays_across_restart_and_pre_dispatch(tmp_path: Path) -> None:
    db_path = tmp_path / "terminal" / "ledger.sqlite3"
    original = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-1")
    assert original.reserve("op-det", "dig-2").allowed is True
    original.mark_dispatched("op-det")
    assert original.phase_of("op-det") == Phase.DISPATCHED
    original.mark_terminal("op-det", OutcomeCode.TOOL_PARSE_ERROR)
    original_replay = original.reserve("op-det", "dig-2")
    restarted = OperationLedgerV2(db_path, enabled=lambda: True, owner_token="tok-2")
    replay = restarted.reserve("op-det", "dig-2")
    for decision in (original_replay, replay):
        assert (decision.phase, decision.reason) == (Phase.TERMINAL, "terminal_replay")
        _assert_blocked(decision, OutcomeCode.TOOL_PARSE_ERROR, 1)
    parameters = signature(check_v2_pre_dispatch)
    inputs = {
        "ledger": restarted, "decision": replay, "op_id": "op-det", "operation_id": "op-det",
        "digest": "dig-2", "request_digest": "dig-2", "attempt_index": 1,
        "queue_depth": 0, "active_count": 0,
    }
    call = parameters.bind(**{name: inputs[name] for name in parameters.parameters if name in inputs})
    with pytest.raises(LedgerBlockedError) as caught:
        check_v2_pre_dispatch(*call.args, **call.kwargs)
    assert caught.value.outcome.code == OutcomeCode.TOOL_PARSE_ERROR
    assert (caught.value.outcome.http_status, caught.value.submit_count) == (422, 1)
    assert caught.value.outcome.retryable is False

def test_reservation_is_persisted_in_private_wal_database(tmp_path: Path) -> None:
    db_path = tmp_path / "private" / "ledger.sqlite3"
    ledger = OperationLedgerV2(db_path, enabled=lambda: True)
    assert ledger.reserve("op-wal", "dig-wal").allowed is True
    assert db_path.exists()
    assert (S_IMODE(db_path.stat().st_mode), S_IMODE(db_path.parent.stat().st_mode)) == (0o600, 0o700)
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert any("'op-wal'" in row and "'dig-wal'" in row for row in connection.iterdump())
    record = ledger.get_record("op-wal")
    assert record is not None
    assert (record.phase, record.submit_count) == (Phase.RESERVED, 1)

def test_ledger_rejects_database_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "target.sqlite3"
    original = b"ledger symlink target"
    target.write_bytes(original)
    db_path = tmp_path / "private" / "ledger.sqlite3"
    db_path.parent.mkdir(mode=0o700)
    db_path.symlink_to(target)
    with pytest.raises(OSError):
        OperationLedgerV2(db_path, enabled=lambda: True).reserve("op-link", "dig-link")
    assert db_path.is_symlink() and target.read_bytes() == original
    fifo = db_path.with_name("pipe.sqlite3")
    os.mkfifo(fifo, mode=0o600)
    monkeypatch.setattr(
        sqlite3, "connect", lambda *_args, **_kwargs: pytest.fail("SQLite received a FIFO")
    )
    with pytest.raises(OSError):
        OperationLedgerV2(fifo, enabled=lambda: True).reserve("op-p", "d")

@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        (None, True), (Phase.ADMITTED, True), (Phase.QUEUED, True),
        (Phase.RESERVED, False), (Phase.DISPATCHED, False), (Phase.TERMINAL, False),
        (Phase.SUBMISSION_UNKNOWN, False), ("UNKNOWN_X", False),
    ],
)
def test_failover_phase_contract(phase: Phase | str | None, expected: bool) -> None:
    assert is_failover_allowed_phase(phase) is expected

def test_terminal_outcome_table_contract() -> None:
    for code, outcome in OUTCOME_TABLE.items():
        if code != OutcomeCode.COMPLETED:
            assert outcome.http_status != 200 and outcome.auto_resend is False, code
    for code in (OutcomeCode.RESUME_CONFLICT, OutcomeCode.PROMPT_REWRITTEN):
        outcome = OUTCOME_TABLE[code]
        assert (outcome.http_status, outcome.reset_header) == (409, "cold")
        assert outcome.preserve_acked_checkpoint is True

@pytest.mark.parametrize(
    ("schema", "raw_code", "expected"),
    [
        (None, "done", OutcomeCode.COMPLETED),
        (RESUME_SCHEMA_V1, "resume_conflict_reset_cold", OutcomeCode.PROMPT_REWRITTEN),
        (RESUME_SCHEMA_V1, "tool_call_parse_error", OutcomeCode.TOOL_PARSE_ERROR),
        (RESUME_SCHEMA_V1, "unknown_outcome", OutcomeCode.TURN_FAILED),
        (RESUME_SCHEMA_V2, OutcomeCode.PROMPT_REWRITTEN.value, OutcomeCode.PROMPT_REWRITTEN),
        (RESUME_SCHEMA_V2, OutcomeCode.TOOL_PARSE_ERROR.value, OutcomeCode.TOOL_PARSE_ERROR),
        (RESUME_SCHEMA_V2, OutcomeCode.COMPLETED.value, OutcomeCode.COMPLETED),
        (RESUME_SCHEMA_V2, "unknown_outcome", OutcomeCode.TURN_FAILED),
    ],
)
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
    outcome = resolve_outcome(OutcomeCode.TOOL_PARSE_ERROR)
    with pytest.raises(ValueError):
        replace(outcome, http_status=200)
    error = resolve_outcome(OutcomeCode.TURN_FAILED).to_wire_dict()["error"]
    assert isinstance(error, dict)
    assert error["message"] == "turn_failed"
    decision = classify_resume_decision_v2("echo_mismatch", has_acked_checkpoint=True)
    assert decision is OutcomeCode.RESUME_CONFLICT
    assert classify_resume_decision_v2("echo_mismatch", has_acked_checkpoint=False) is None
    conflict = resolve_outcome(OutcomeCode.RESUME_CONFLICT)
    assert str(ResumeV2ConflictError(conflict)) == "resume_conflict"
    assert parse_turn_record({"outcome_code": 123}).code is OutcomeCode.TURN_FAILED
    assert str(SubmissionUnknownError(resolve_outcome(OutcomeCode.SUBMISSION_UNKNOWN))) == "submission_unknown"

def test_purge_expired_keeps_unexpired_record(tmp_path: Path) -> None:
    db_path = tmp_path / "expiry" / "ledger.sqlite3"
    short = OperationLedgerV2(db_path, config=LedgerV2Config(ttl_s=60), enabled=lambda: True)
    long = OperationLedgerV2(db_path, config=LedgerV2Config(ttl_s=3600), enabled=lambda: True)
    for ledger, op_id in ((short, "expired"), (long, "fresh")):
        assert ledger.reserve(op_id, "dig-expiry").allowed is True
        ledger.mark_dispatched(op_id)
        ledger.mark_terminal(op_id, OutcomeCode.COMPLETED)
    assert long.purge_expired(now_ts=int(time.time()) + 300) == 1
    assert long.get_record("expired") is None
    fresh = long.get_record("fresh")
    assert fresh is not None
    assert (fresh.phase, fresh.submit_count) == (Phase.TERMINAL, 1)

@pytest.mark.parametrize("phase", [Phase.RESERVED, Phase.DISPATCHED])
def test_mark_submission_unknown_preserves_submit_count(tmp_path: Path, phase: Phase) -> None:
    ledger = OperationLedgerV2(tmp_path / "unknown" / "ledger.sqlite3", enabled=lambda: True)
    assert ledger.reserve("op-unknown", "dig-unknown").allowed is True
    if phase == Phase.DISPATCHED:
        ledger.mark_dispatched("op-unknown")
    assert ledger.phase_of("op-unknown") == phase
    ledger.mark_submission_unknown("op-unknown")
    _assert_unknown_record(ledger.get_record("op-unknown"))
