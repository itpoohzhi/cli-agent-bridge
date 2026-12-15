"""Регрессионные тесты F-004: неполное окно после восстановления по пробе."""

from __future__ import annotations

import pytest

from core.sq_transition import (
    EventKind,
    PairHealthRecord,
    TransitionEvent,
    transition,
)
from core.sq_types import (
    ConfigSnapshot,
    Effect,
    EffectKind,
    HealthState,
    Outcome,
    PairKey,
)

PAIR = PairKey("model", "transport")
CONFIG = ConfigSnapshot(True, 5, 300.0, 60.0)
CLEAR_EFFECTS = (
    EffectKind.PERSIST_CHECKPOINT,
    EffectKind.MIRROR_CACHE_CLEAR,
    EffectKind.EMIT_METRIC,
)


def _kinds(effects: tuple[Effect, ...]) -> tuple[EffectKind, ...]:
    return tuple(effect.kind for effect in effects)


@pytest.mark.parametrize(
    "initial_state",
    [HealthState.QUARANTINED, HealthState.PROBING],
)
def test_probe_recovery_opens_incomplete_window_and_requires_five_failures(
    initial_state: HealthState,
) -> None:
    """F-004: успешная проба открывает неполное окно и требует 5 ошибок до карантина."""
    record = PairHealthRecord(
        PAIR,
        state=initial_state,
        consecutive_failures=5,
        quarantine_until_s=305.0,
    )
    record, effects = transition(
        record,
        TransitionEvent(EventKind.PROBE_RESULT, 21.0, outcome=Outcome.SUCCESS),
        CONFIG,
    )
    assert (
        record.state,
        record.consecutive_failures,
        record.quarantine_until_s,
        record.window_incomplete_until_s,
        _kinds(effects),
    ) == (HealthState.LIVE, 0, 0.0, 321.0, CLEAR_EFFECTS)
    for expected_failures, at_s in enumerate((22.0, 23.0, 24.0, 25.0), start=1):
        record, _ = transition(
            record,
            TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503),
            CONFIG,
        )
        assert (
            record.state,
            record.consecutive_failures,
            record.window_incomplete_until_s,
        ) == (HealthState.LIVE, expected_failures, 321.0)
    record, _ = transition(
        record,
        TransitionEvent(EventKind.TRAFFIC_FAILURE, 26.0, outcome=Outcome.FAIL_503),
        CONFIG,
    )
    assert (
        record.state,
        record.consecutive_failures,
        record.quarantine_until_s,
        record.window_incomplete_until_s,
    ) == (HealthState.QUARANTINED, 5, 326.0, 321.0)


def test_completed_window_expiry_does_not_restart_incomplete_window() -> None:
    """F-004: завершённое полное окно не переоткрывает неполное окно после обнуления метки."""
    record, _ = transition(
        PairHealthRecord(PAIR),
        TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0),
        CONFIG,
    )
    assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 310.0)
    record, _ = transition(
        record,
        TransitionEvent(EventKind.TRAFFIC_SUCCESS, 310.0),
        CONFIG,
    )
    assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 0.0)
    for expected_failures, at_s in enumerate((311.0, 312.0), start=1):
        record, _ = transition(
            record,
            TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503),
            CONFIG,
        )
        assert (
            record.state,
            record.consecutive_failures,
            record.window_incomplete_until_s,
        ) == (HealthState.LIVE, expected_failures, 0.0)
    for expected_failures, at_s, expected_until in (
        (3, 313.0, 613.0),
        (4, 314.0, 614.0),
    ):
        record, _ = transition(
            record,
            TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503),
            CONFIG,
        )
        assert (
            record.state,
            record.consecutive_failures,
            record.quarantine_until_s,
            record.window_incomplete_until_s,
        ) == (HealthState.QUARANTINED, expected_failures, expected_until, 0.0)
