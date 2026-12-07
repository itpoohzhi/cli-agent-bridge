"""OPEN-02: локальное противодавление, реплей инцидента и бюджеты контракта."""

from __future__ import annotations

import json
from pathlib import Path
from time import perf_counter_ns
from types import SimpleNamespace

import pytest

from core.local_backpressure import (
    OutcomeScope,
    classify_outcome_scope,
    is_local_backpressure_exception,
    is_local_backpressure_reason,
    local_backpressure_policy,
)
from core.quarantine_machine import (
    EngineContext,
    Event,
    Ledger,
    QuarantineConfig,
    RecordDict,
    record_event,
    tick,
)
from core.quarantine_machine.classify import is_counting_failure, is_ignored_class
from core.quarantine_machine.windows import apply_grace_ok
from core.quarantine_outcome import QuarantineOutcome, penalty_filter, terminal_outcome
from core.quarantine_v2_config import classify_bridge_reason
from core.stdio_resident.process_pool import SlotLeaseTimeoutError

KEY = "minimax-m4|qoder-acp"
T0 = 1_750_000_000.0
MARKERS = (
    local_backpressure_policy().error_type,
    "slot_lease_timeout",
    "slot_wait_queue_full",
    "timed out waiting for a provider admission permit",
    "timed out waiting for a resident process slot",
)


@pytest.fixture
def ctx(tmp_path: Path) -> EngineContext:
    hard_exclude = tmp_path / "hard-exclude.json"
    hard_exclude.write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    return EngineContext(QuarantineConfig(), tmp_path, hard_exclude)


def _terminal(reason: str) -> QuarantineOutcome:
    sink = SimpleNamespace(status=503, error_type=lambda: reason)
    outcome = terminal_outcome(
        sink, model_id="minimax-m4", request_id="open02", transport="qoder-acp"
    )
    assert outcome is not None
    return outcome


def _record(ctx: EngineContext) -> RecordDict:
    return Ledger(ctx.state_dir).read_snapshot()["records"][KEY]


def _reasons(ctx: EngineContext) -> list[str]:
    lines = (ctx.state_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line)["reason"] for line in lines]


def _storm(ctx: EngineContext, count: int) -> None:
    for offset in range(count):
        result = record_event(ctx, Event(KEY, "ROUTE"), T0 + offset)
        assert result is not None and result["state"] == "GRACE"
    assert _record(ctx)["landing_due_at"] == T0 + 600.0
    assert _reasons(ctx).count("GRACE_TRIGGER_STORM") == 1


@pytest.mark.parametrize("marker", MARKERS)
@pytest.mark.parametrize("prefix", ("", "http_503:", "pre_dispatch:"))
def test_local_backpressure_defense_in_depth(marker: str, prefix: str) -> None:
    reason = prefix + marker
    assert is_local_backpressure_reason(reason) is True
    assert classify_bridge_reason(reason) == "LOCAL_BACKPRESSURE"
    assert is_ignored_class("LOCAL_BACKPRESSURE") is True
    assert is_counting_failure("LOCAL_BACKPRESSURE") is False
    outcome = _terminal(reason)
    assert outcome.scope is OutcomeScope.LOCAL_BACKPRESSURE
    assert penalty_filter(outcome) is None


def test_slot_lease_exception_is_local_without_text_marker() -> None:
    exc = SlotLeaseTimeoutError("нет свободного допуска")
    assert is_local_backpressure_exception(exc) is True
    assert classify_outcome_scope(exc=exc) is OutcomeScope.LOCAL_BACKPRESSURE
    sink = SimpleNamespace(status=503, exception=exc, error_type=lambda: "upstream_timeout")
    out = terminal_outcome(sink, model_id="minimax-m4", request_id="open02", transport="qoder-acp")
    assert out is not None and out.scope is OutcomeScope.LOCAL_BACKPRESSURE
    assert penalty_filter(out) is None


@pytest.mark.parametrize("jitter_unit", (-1.0, 0.0, 0.5, 1.0, 2.0, float("nan")))
def test_local_backpressure_retry_contract(jitter_unit: float) -> None:
    policy = local_backpressure_policy(jitter_unit)
    assert policy.status_code == 503
    assert policy.penalty_allowed is False
    assert 1 <= policy.retry_after_s <= 15


@pytest.mark.parametrize(
    "reason",
    ("http_503", "http_503: upstream overloaded", "pre_dispatch", "upstream_timeout", ""),
)
def test_upstream_reasons_are_not_local_backpressure(reason: str) -> None:
    assert is_local_backpressure_reason(reason) is False
    assert classify_bridge_reason(reason) != "LOCAL_BACKPRESSURE"
    assert classify_outcome_scope(reason) is OutcomeScope.UPSTREAM_HEALTH
    outcome = _terminal(reason)
    assert outcome.scope is OutcomeScope.UPSTREAM_HEALTH
    assert penalty_filter(outcome) is outcome


def test_plain_http_503_still_counts_as_route_failure() -> None:
    assert classify_bridge_reason("http_503") == "ROUTE"
    assert is_counting_failure("ROUTE") is True
    assert is_ignored_class("ROUTE") is False


def test_local_refusals_leave_live_record_unchanged(ctx: EngineContext) -> None:
    assert record_event(ctx, Event(KEY, "OK_200"), T0) is not None
    before = _record(ctx)
    for offset in range(4):
        event = Event(KEY, classify_bridge_reason("http_503:slot_lease_timeout"))
        assert record_event(ctx, event, T0 + offset + 1) is None
    after = _record(ctx)
    assert after == before
    assert after["state"] == "LIVE"
    assert after["fail_timestamps"] == []
    assert after["landing_due_at"] is None
    assert _reasons(ctx).count("LOCAL_BACKPRESSURE") == 4


def test_incident_replay_cancels_pending_landing(ctx: EngineContext) -> None:
    _storm(ctx, 4)
    first = record_event(ctx, Event(KEY, "OK_200"), T0 + 20)
    assert first is not None and first["state"] == "GRACE"
    assert first["healthy_streak"] == 1
    assert first["landing_due_at"] == T0 + 600.0
    assert ctx.cfg.HEALTHY_STREAK_REQUIRED == 2
    second = record_event(ctx, Event(KEY, "OK_200"), T0 + 21)
    assert second is not None and second["state"] == "LIVE"
    assert second["landing_due_at"] is None
    assert second["healthy_streak"] == 0
    assert _reasons(ctx).count("GRACE_CLOSED_TO_LIVE") == 1
    assert tick(ctx, T0 + 624.0) is True
    assert _record(ctx)["state"] == "LIVE"
    assert _reasons(ctx).count("GRACE_TO_QUARANTINE") == 0


def test_real_failure_interrupts_recovery_and_quarantines(ctx: EngineContext) -> None:
    _storm(ctx, 3)
    first = record_event(ctx, Event(KEY, "OK_200"), T0 + 20)
    assert first is not None and first["state"] == "GRACE"
    assert first["healthy_streak"] == 1
    failure = record_event(ctx, Event(KEY, "ROUTE"), T0 + 21)
    assert failure is not None and failure["state"] == "GRACE"
    assert failure["healthy_streak"] == 0
    assert failure["landing_due_at"] == T0 + 600.0
    assert tick(ctx, T0 + 624.0) is True
    landed = _record(ctx)
    assert landed["state"] == "QUARANTINE"
    assert landed["quarantine_until"] == T0 + 624.0 + 1800.0
    assert _reasons(ctx).count("GRACE_TO_QUARANTINE") == 1


def test_warm_classifier_and_outcome_filter_p95_and_grace_ledger_size(ctx: EngineContext) -> None:
    """Проверяет p95 классификатора с фильтром исходов и размер GRACE-леджера."""
    reasons = tuple(prefix + marker for prefix in ("", "http_503:", "pre_dispatch:") for marker in MARKERS)
    reasons += ("http_503", "http_503: upstream overloaded", "upstream_timeout", "")
    inputs = tuple((reason, _terminal(reason)) for reason in reasons)
    for reason, outcome in inputs:
        classify_bridge_reason(reason)
        penalty_filter(outcome)
    elapsed_ns: list[int] = []
    for index in range(128):
        reason, outcome = inputs[index % len(inputs)]
        started = perf_counter_ns()
        klass = classify_bridge_reason(reason)
        filtered = penalty_filter(outcome)
        elapsed_ns.append(perf_counter_ns() - started)
        assert (filtered is None) == (klass == "LOCAL_BACKPRESSURE")
    assert len(elapsed_ns) == 128
    p95_ns = sorted(elapsed_ns)[int(len(elapsed_ns) * 0.95)]
    assert p95_ns <= 2_000_000, f"p95: {p95_ns / 1e6:.3f} мс"
    _storm(ctx, 4)
    assert _record(ctx)["state"] == "GRACE"
    ledger_bytes = (ctx.state_dir / "ledger-v2.json").read_bytes()
    assert len(ledger_bytes) <= 4096


@pytest.mark.parametrize("streak", ("missing", None, 0))
def test_old_ledger_without_probe_fields_recovers_to_live(ctx: EngineContext, streak: str | int | None) -> None:
    snapshot = {"schema_version": 2, "meta": {}, "records": {KEY: {
        "key": KEY, "model": "minimax-m4", "transport": "qoder-acp", "state": "GRACE",
        "escalation_level": 0, "quarantine_until": None, "amnesty_at": None,
        "probe_locked_until": None, "probe_attempted_at": None,
        "probe_count": 0, "probe_extensions": 0, "healthy_streak": 0,
        "last_ok_at": None, "last_event_at": T0 + 3, "grace_started_at": T0,
        "landing_due_at": T0 + 600, "fail_timestamps": [T0, T0 + 1, T0 + 2, T0 + 3],
        "sparse_fail_timestamps": [T0, T0 + 1, T0 + 2, T0 + 3],
        "legacy": False, "legacy_fails": None,
    }}}
    path = ctx.state_dir / "ledger-v2.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    restored = EngineContext(ctx.cfg, ctx.state_dir, ctx.hard_exclude_path)
    persisted = _record(restored)
    assert "probe_request_id" not in persisted
    assert "probe_last_activity_at" not in persisted
    rec = json.loads(json.dumps(persisted))
    if streak == "missing":
        del rec["healthy_streak"]
    else:
        rec["healthy_streak"] = streak
    assert apply_grace_ok(rec, T0 + 20, ctx.cfg) is False
    assert rec["healthy_streak"] == 1
    first = record_event(restored, Event(KEY, "OK_200"), T0 + 20)
    assert first is not None and first["state"] == "GRACE"
    assert first["healthy_streak"] == 1 and first["landing_due_at"] is not None
    second = record_event(restored, Event(KEY, "OK_200"), T0 + 21)
    assert second is not None and second["state"] == "LIVE"
    assert second["healthy_streak"] == 0 and second["landing_due_at"] is None
    assert _record(restored) == second
    assert _reasons(restored).count("GRACE_CLOSED_TO_LIVE") == 1
