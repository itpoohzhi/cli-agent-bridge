"""W14 CLM-05/OPEN-06: two real processes share one WAL operation ledger.

Each of the 5,000 operation keys is attempted once by each process. Admission
must be unique across the process boundary, and every admitted operation must be
fully published with zero duplicate admissions and zero errors.
"""
from __future__ import annotations

import multiprocessing
import os
import queue
import sqlite3
import time
from multiprocessing.queues import Queue as MpQueue
from multiprocessing.synchronize import Event as MpEvent
from pathlib import Path
from typing import TypedDict, cast

import pytest

from core.bridge_config_domain import merge_bridge_env
from core.bridge_env_schema import BridgeEnvError
from core.operation_ledger import AttemptOptions, DurableOperationLedger
from core.sse_terminal_contract import TerminalReasonCode

_UNIQUE_OPERATIONS = 5_000
_ROUTE = "/v1/chat/completions"
_TRUSTED = AttemptOptions(requested_budget=2, trusted_caller=True)
_EXPECTED_REFUSALS = frozenset(
    {
        TerminalReasonCode.OPERATION_IN_FLIGHT,
        TerminalReasonCode.OPERATION_ALREADY_COMMITTED,
    }
)


class _WorkerReport(TypedDict):
    pid: int
    available: bool
    admitted_ids: list[int]
    rejected: int
    errors: int


def _ledger_worker(
    ledger_path: str,
    ready: MpEvent,
    start: MpEvent,
    results: MpQueue[_WorkerReport],
) -> None:
    ledger = DurableOperationLedger(Path(ledger_path))
    ready.set()
    if not ledger.available or not start.wait(timeout=30):
        results.put(
            {
                "pid": os.getpid(),
                "available": ledger.available,
                "admitted_ids": [],
                "rejected": 0,
                "errors": 1,
            }
        )
        return

    admitted_ids: list[int] = []
    rejected = 0
    errors = 0
    for index in range(_UNIQUE_OPERATIONS):
        operation_id = f"operation-{index:05d}"
        decision = ledger.begin_attempt(operation_id, _ROUTE, operation_id, _TRUSTED)
        if decision.allowed:
            admitted_ids.append(index)
            if not ledger.mark_publish_intent(operation_id, _ROUTE) or not ledger.mark_published(
                operation_id, _ROUTE
            ):
                errors += 1
        elif decision.reason_code in _EXPECTED_REFUSALS:
            rejected += 1
        else:
            errors += 1

    results.put(
        {
            "pid": os.getpid(),
            "available": True,
            "admitted_ids": admitted_ids,
            "rejected": rejected,
            "errors": errors,
        }
    )


def test_real_ledger_pair_has_unique_admissions_and_healthy_wal(tmp_path: Path) -> None:
    ledger_path = (tmp_path / "retry-ledger.sqlite3").resolve()
    bootstrap = DurableOperationLedger(ledger_path)
    assert bootstrap.available is True

    ctx = multiprocessing.get_context("spawn")
    ready_events: list[MpEvent] = [ctx.Event(), ctx.Event()]
    start: MpEvent = ctx.Event()
    results: MpQueue[_WorkerReport] = ctx.Queue()
    processes = [
        ctx.Process(
            target=_ledger_worker,
            args=(str(ledger_path), ready_events[idx], start, results),
        )
        for idx in range(2)
    ]

    for process in processes:
        process.start()
    reports: list[_WorkerReport] = []
    try:
        for ready in ready_events:
            assert ready.wait(timeout=30), "worker failed to initialize shared ledger"
        start.set()
        deadline = time.monotonic() + 55
        while len(reports) < len(processes) and time.monotonic() < deadline:
            try:
                reports.append(results.get(timeout=1))
            except queue.Empty:
                continue
        assert len(reports) == len(processes)
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
    finally:
        start.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        results.close()
        results.join_thread()

    assert all(report["available"] for report in reports)
    worker_pids = {report["pid"] for report in reports}
    assert len(worker_pids) == 2
    assert os.getpid() not in worker_pids

    admitted_sets = [set(report["admitted_ids"]) for report in reports]
    total_unique_admitted = len(admitted_sets[0] | admitted_sets[1])
    duplicate_admissions = len(admitted_sets[0] & admitted_sets[1])
    total_admitted = sum(len(report["admitted_ids"]) for report in reports)
    total_rejected = sum(report["rejected"] for report in reports)
    errors = sum(report["errors"] for report in reports)

    assert total_admitted + total_rejected + errors == _UNIQUE_OPERATIONS * 2
    assert total_unique_admitted == 5_000
    assert total_admitted == 5_000
    assert duplicate_admissions == 0
    assert errors == 0

    with sqlite3.connect(ledger_path) as conn:
        journal_row = cast(tuple[str], conn.execute("PRAGMA journal_mode").fetchone())
        integrity_row = cast(tuple[str], conn.execute("PRAGMA integrity_check").fetchone())
        admitted_row = cast(
            tuple[int],
            conn.execute(
                "SELECT COUNT(DISTINCT operation_id) FROM operations WHERE state='PUBLISHED'"
            ).fetchone(),
        )
        invalid_row = cast(
            tuple[int],
            conn.execute(
                "SELECT COUNT(*) FROM operations WHERE state != 'PUBLISHED' OR attempts != 1"
            ).fetchone(),
        )
    assert journal_row[0].lower() == "wal"
    assert integrity_row[0].lower() == "ok"
    assert admitted_row[0] == 5_000
    assert invalid_row[0] == 0


def test_agy_durable_ledger_fails_closed_but_default_false_keeps_shared_path() -> None:
    ledger_path = "/srv/bridge/_shared/retry-ledger.sqlite3"
    with pytest.raises(BridgeEnvError) as excinfo:
        _ = merge_bridge_env(
            profile="agy",
            generation_env={},
            common_env=None,
            common_env_path=None,
            defaults={
                "BRIDGE_DURABLE_RETRY_LEDGER": "true",
                "BRIDGE_OPERATION_LEDGER_PATH": ledger_path,
            },
        )
    assert excinfo.value.code == "AGY_DURABLE_LEDGER_UNSUPPORTED_PHASE1"

    effective = merge_bridge_env(
        profile="agy",
        generation_env={},
        common_env=None,
        common_env_path=None,
        defaults={"BRIDGE_OPERATION_LEDGER_PATH": ledger_path},
    )
    assert effective.durable_retry_ledger is False
    assert effective.operation_ledger_path == ledger_path
