"""W14 CLM-04/OPEN-01/OPEN-02: crash identity and cross-profile ledger isolation."""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
from multiprocessing.queues import Queue as MpQueue
from multiprocessing.synchronize import Event as MpEvent
from pathlib import Path
from typing import TypedDict, cast

import pytest

from core.operation_ledger import AttemptDecision, AttemptOptions, DurableOperationLedger, OperationState
from core.sse_terminal_contract import TerminalReasonCode
from deploy.generation_invariants import PairInvariantError, validate_cross_profile_ledgers

_ROUTE = "/v1/chat/completions"
_TRUSTED = AttemptOptions(requested_budget=4, trusted_caller=True)


class _CrashCheckReport(TypedDict):
    available: bool
    allowed: bool
    attempt: int
    state: str
    reason: str
    marked_unknown: int
    persisted_state: str
    persisted_attempts: int
    integrity: str


def _original_crash_worker(ledger_path: str, done: MpEvent) -> None:
    ledger = DurableOperationLedger(Path(ledger_path))
    assert ledger.available
    decision = ledger.begin_attempt("crashed-operation", _ROUTE, "body-digest", _TRUSTED)
    assert decision.allowed is True
    assert decision.state == OperationState.IN_FLIGHT
    done.set()
    os.kill(os.getpid(), 9)


def _report_identity_decision(ledger_path: str, results: MpQueue[_CrashCheckReport]) -> None:
    """Open the same WAL DB after the original process has died."""
    ledger = DurableOperationLedger(Path(ledger_path))
    decision = ledger.begin_attempt("crashed-operation", _ROUTE, "body-digest", _TRUSTED)
    with sqlite3.connect(ledger.path) as conn:
        integrity_row = cast(tuple[str], conn.execute("PRAGMA integrity_check").fetchone())
        persisted_row = cast(
            tuple[str, int, int, str],
            conn.execute(
                "SELECT state, attempts, owner_pid, owner_token FROM operations WHERE operation_id=? AND route=?",
                ("crashed-operation", _ROUTE),
            ).fetchone(),
        )
    results.put(
        {
            "available": ledger.available,
            "allowed": decision.allowed,
            "attempt": decision.attempt,
            "state": str(decision.state),
            "reason": decision.reason_code,
            "marked_unknown": ledger.marked_unknown,
            "persisted_state": persisted_row[0],
            "persisted_attempts": persisted_row[1],
            "integrity": integrity_row[0],
        }
    )


def test_crash_identity_remains_unknown_and_is_not_automatically_replayed(tmp_path: Path) -> None:
    ledger_path = (tmp_path / "shared-wal.sqlite3").resolve()
    ctx = multiprocessing.get_context("spawn")
    old_generation_done: MpEvent = ctx.Event()
    replacement_ready: MpQueue[_CrashCheckReport] = ctx.Queue()

    original = ctx.Process(
        target=_original_crash_worker,
        args=(str(ledger_path), old_generation_done),
    )
    original.start()
    try:
        assert old_generation_done.wait(timeout=30), "original worker did not commit IN_FLIGHT state"
        original.join(timeout=30)
        assert original.exitcode == -9, "worker must simulate SIGKILL rather than graceful shutdown"

        replacement = ctx.Process(
            target=_report_identity_decision,
            args=(str(ledger_path), replacement_ready),
        )
        replacement.start()
        try:
            report = replacement_ready.get(timeout=30)
            replacement.join(timeout=30)
            assert replacement.exitcode == 0
        finally:
            if replacement.is_alive():
                replacement.terminate()
                replacement.join(timeout=10)
            replacement_ready.close()
            replacement_ready.join_thread()
    finally:
        if original.is_alive():
            original.kill()
            original.join(timeout=10)

    assert report["available"] is True
    assert report["allowed"] is False
    assert report["state"] == OperationState.UNKNOWN
    assert report["reason"] == TerminalReasonCode.OPERATION_ALREADY_COMMITTED
    assert report["marked_unknown"] == 1
    assert report["persisted_state"] == OperationState.UNKNOWN
    assert report["persisted_attempts"] == 1
    assert report["integrity"].lower() == "ok"

    reopened = DurableOperationLedger(ledger_path)
    denied: AttemptDecision = reopened.begin_attempt("crashed-operation", _ROUTE, "body-digest", _TRUSTED)
    assert denied.allowed is False
    assert denied.state == OperationState.UNKNOWN
    with sqlite3.connect(ledger_path) as conn:
        integrity_row = cast(tuple[str], conn.execute("PRAGMA integrity_check").fetchone())
        assert integrity_row[0].lower() == "ok"


def test_cross_profile_ledgers_reject_shared_path(tmp_path: Path) -> None:
    shared = str((tmp_path / "retry-ledger.sqlite3").resolve())
    with pytest.raises(PairInvariantError) as excinfo:
        validate_cross_profile_ledgers(shared, shared)
    assert excinfo.value.code == "CROSS_PROFILE_LEDGER_COLLISION"

    hub = str((tmp_path / "hub.sqlite3").resolve())
    agy = str((tmp_path / "agy.sqlite3").resolve())
    assert validate_cross_profile_ledgers(hub, agy) is None
