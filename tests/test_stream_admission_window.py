"""Tests for sliding activity windows and replay admission budgets."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

DEFAULT_TOTAL_S = 1020.0
DEFAULT_RESERVE_S = 5.5
DEFAULT_BACKOFF_CAP_S = 8.0


class _VirtualClock:
    """Deterministic virtual clock for zero-sleep deadline tests."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now


def _load_orchestrator_cls() -> Any:
    mod = importlib.import_module("core.stream_resilience_runtime")
    return mod.MidstreamReplayOrchestrator


def _make_orchestrator(
    clock: _VirtualClock,
    overrides: dict[str, Any] | None = None,
) -> Any:
    runtime = importlib.import_module("core.stream_resilience_runtime")
    cfg: dict[str, Any] = {
        "retry_total_budget_s": DEFAULT_TOTAL_S,
        "retry_reserve_s": DEFAULT_RESERVE_S,
        "backoff_cap_s": DEFAULT_BACKOFF_CAP_S,
        "max_retries": 2,
        "first_event_timeout_s": 120.0,
        "sliding_idle_timeout_s": 300.0,
        "safety_cap_s": 3600.0,
        "admission_contract_enabled": True,
        "sliding_activity_window_enabled": True,
    }
    if overrides:
        cfg.update(overrides)
    return _load_orchestrator_cls()(
        runtime.StreamResilienceConfig(**cfg),
        clock=clock.now,
        sleeper=clock.advance,
    )


@pytest.fixture(autouse=True)
def _isolate_config(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = importlib.import_module("core.stream_resilience_runtime")
    monkeypatch.setattr(
        runtime.StreamResilienceConfig,
        "flag_enabled",
        lambda self, name: bool(getattr(self, name)),
    )


def _arm(orch: Any) -> None:
    orch.arm_attempt(orch.attempt_budget_s(0))


def test_first_delta_at_121s_with_first_event_840_succeeds() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(clock, {"first_event_timeout_s": 840.0})
    _arm(orch)
    assert orch.deadline_s() > 121.0
    clock.advance(121.0)
    orch.record_upstream_activity(True)
    clock.advance(4.0)
    assert orch.had_progress()
    assert clock.now() < orch.deadline_s()


def test_first_event_120_without_delta_times_out() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(clock)
    _arm(orch)
    assert orch.deadline_s() == pytest.approx(120.0)
    clock.advance(200.0)
    assert clock.now() > orch.deadline_s()
    assert not orch.had_progress()


def test_init_and_heartbeat_do_not_extend_first_event_deadline() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(clock, {"max_retries": 0})
    _arm(orch)
    for delay_s in (30.0, 30.0, 30.0, 25.0):
        clock.advance(delay_s)
        orch.record_upstream_activity(False)
        assert orch.deadline_s() == pytest.approx(120.0)
    clock.advance(10.0)
    assert clock.now() > orch.deadline_s()
    assert not orch.had_progress()


def test_heartbeat_after_delta_does_not_extend_idle_deadline() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(
        clock, {"sliding_idle_timeout_s": 100.0, "max_retries": 0}
    )
    _arm(orch)
    clock.advance(10.0)
    orch.record_upstream_activity(True)
    for delay_s in (40.0, 40.0):
        clock.advance(delay_s)
        orch.record_upstream_activity(False)
        assert orch.deadline_s() == pytest.approx(110.0)
    clock.advance(25.0)
    assert clock.now() > orch.deadline_s()
    assert orch.had_progress()


def test_chunks_every_200s_exceed_attempt_budget_and_succeed() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(
        clock,
        {"first_event_timeout_s": 240.0, "safety_cap_s": 1800.0},
    )
    budget = orch.attempt_budget_s(0)
    orch.arm_attempt(budget)
    for _ in range(6):
        clock.advance(200.0)
        assert clock.now() < orch.deadline_s()
        orch.record_upstream_activity(True)
    clock.advance(50.0)
    assert clock.now() > budget
    assert clock.now() < orch.deadline_s()
    assert orch.had_progress()


def test_idle_gap_after_first_chunk_triggers_idle_timeout() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(
        clock, {"sliding_idle_timeout_s": 150.0, "max_retries": 0}
    )
    _arm(orch)
    clock.advance(20.0)
    orch.record_upstream_activity(True)
    assert orch.deadline_s() == pytest.approx(170.0)
    clock.advance(160.0)
    assert clock.now() > orch.deadline_s()
    assert orch.had_progress()


def test_safety_cap_reached_triggers_safety_cap_timeout() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(clock, {"safety_cap_s": 500.0, "max_retries": 0})
    _arm(orch)
    for _ in range(4):
        clock.advance(100.0)
        assert clock.now() < orch.deadline_s()
        orch.record_upstream_activity(True)
    assert orch.deadline_s() == pytest.approx(500.0)
    clock.advance(100.0)
    assert clock.now() >= orch.deadline_s()


def test_admission_contract_disabled_preserves_legacy_budgets() -> None:
    clock = _VirtualClock()
    common = {
        "admission_contract_enabled": False,
        "first_event_timeout_s": 840.0,
    }
    orch_single = _make_orchestrator(clock, {**common, "max_retries": 0})
    orch_multi = _make_orchestrator(
        clock,
        {
            **common,
            "max_retries": 2,
            "first_event_timeout_s": 120.0,
            "sliding_activity_window_enabled": False,
        },
    )
    assert orch_single.attempt_budget_s(0) == pytest.approx(1014.5, abs=1e-3)
    assert orch_multi.attempt_budget_s(0) == pytest.approx(338.167, abs=1e-3)


def test_pre_output_budget_235_times_out_before_240s() -> None:
    clock = _VirtualClock()
    orch = _make_orchestrator(
        clock,
        {"first_event_timeout_s": 840.0, "pre_output_budget_s": 235.0},
    )
    _arm(orch)
    assert orch.deadline_s() == pytest.approx(235.0)
    assert orch.deadline_s() < 240.0
    clock.advance(235.0)
    assert clock.now() >= orch.deadline_s()
    assert not orch.had_progress()
