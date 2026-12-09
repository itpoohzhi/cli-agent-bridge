"""Проверки таблицы переходов, скользящих сроков и чистоты автомата."""

from dataclasses import FrozenInstanceError, replace
from itertools import product
from random import Random
from time import perf_counter

import pytest

from core.sq_transition import (
    TRANSITION_TABLE, EventKind, PairHealthRecord, TransitionEvent, transition,
)
from core.sq_types import ConfigSnapshot, Effect, EffectKind, HealthState, Outcome, PairKey

PAIR = PairKey("model", "transport")
CONFIG = ConfigSnapshot(True, 5, 300.0, 60.0)
SET_EFFECTS = (EffectKind.MIRROR_CACHE_SET, EffectKind.PERSIST_CHECKPOINT)
CLEAR_EFFECTS = (
    EffectKind.MIRROR_CACHE_CLEAR, EffectKind.PERSIST_CHECKPOINT, EffectKind.EMIT_METRIC,
)


def test_exhaustive_table() -> None:
    """Все 24 комбинации явно присутствуют и исполняются без мутаций."""
    combinations = set(product(HealthState, EventKind))
    assert len(combinations) == 24
    assert set(TRANSITION_TABLE) == combinations
    for state, kind in combinations:
        record = PairHealthRecord(PAIR, state=state)
        event = TransitionEvent(kind, 10.0, outcome=Outcome.FAIL_503)
        result, effects = transition(record, event, CONFIG)
        assert result.pair == PAIR
        assert result.version >= record.version
        assert isinstance(effects, tuple)
        assert transition(record, event, CONFIG) == (result, effects)
        assert record == PairHealthRecord(PAIR, state=state)


@pytest.mark.parametrize("state,kind", list(product(HealthState, EventKind)))
@pytest.mark.parametrize("epoch", [6, 8])
def test_stale_epoch(state: HealthState, kind: EventKind, epoch: int) -> None:
    """Любая несовпадающая эпоха блокирует даже сброс и административные события."""
    record = PairHealthRecord(PAIR, state=state, epoch=7)
    result, effects = transition(record, TransitionEvent(kind, 10.0, epoch=epoch), CONFIG)
    assert result is record
    assert effects == ()


def test_sliding_deadline_and_recovery() -> None:
    """Пятая ошибка закрывает пару; новая ошибка сдвигает срок, успех пробы открывает."""
    record = PairHealthRecord(PAIR)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 0.0,
                            outcome=Outcome.FAIL_429, detail="перегрузка")
    effects: tuple[Effect, ...] = ()
    for index in range(1, 6):
        event = replace(event, at_s=float(index))
        record, effects = transition(record, event, CONFIG)
        assert record.consecutive_failures == index
        assert record.version == index
        assert record.state == (HealthState.LIVE if index < 5 else HealthState.QUARANTINED)
    assert record.quarantine_until_s == 305.0
    assert tuple(effect.kind for effect in effects) == SET_EFFECTS + (EffectKind.EMIT_METRIC,)
    record, effects = transition(record, replace(event, at_s=20.0), CONFIG)
    assert record.quarantine_until_s == 320.0
    assert tuple(effect.kind for effect in effects) == SET_EFFECTS
    assert effects[0].ttl_s == 300.0
    record, effects = transition(
        record, TransitionEvent(EventKind.PROBE_RESULT, 21.0, outcome=Outcome.SUCCESS), CONFIG,
    )
    assert record.state is HealthState.LIVE
    assert record.consecutive_failures == 0
    assert record.quarantine_until_s == 0.0
    assert tuple(effect.kind for effect in effects) == CLEAR_EFFECTS


@pytest.mark.parametrize("state", [HealthState.QUARANTINED, HealthState.PROBING])
@pytest.mark.parametrize("retry,deadline", [(None, 400.0), (600.0, 700.0), (0.0, 400.0)])
def test_failure_never_shortens_deadline(
    state: HealthState, retry: float | None, deadline: float,
) -> None:
    """Трафик сохраняет состояние пробы и учитывает больший Retry-After."""
    record = PairHealthRecord(PAIR, state=state, quarantine_until_s=400.0)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 100.0, retry_after_s=retry)
    result, effects = transition(record, event, CONFIG)
    assert result.state is state
    assert result.quarantine_until_s == deadline
    assert tuple(effect.kind for effect in effects) == SET_EFFECTS
    assert all(effect.pair == PAIR and effect.at_s == 100.0 for effect in effects)
    result, _ = transition(result, replace(event, at_s=50.0), CONFIG)
    assert result.quarantine_until_s == deadline


@pytest.mark.parametrize("state", [HealthState.QUARANTINED, HealthState.PROBING])
@pytest.mark.parametrize("outcome", list(Outcome))
def test_probe_results(state: HealthState, outcome: Outcome) -> None:
    """Все исходы пробы восстанавливают пару либо продлевают карантин."""
    record = PairHealthRecord(PAIR, state=state, consecutive_failures=5,
                              quarantine_until_s=400.0)
    event = TransitionEvent(EventKind.PROBE_RESULT, 200.0, outcome=outcome,
                            retry_after_s=600.0, detail="проба")
    result, effects = transition(record, event, CONFIG)
    assert result.last_outcome is outcome
    assert result.last_detail == "проба"
    if outcome is Outcome.SUCCESS:
        assert result.state is HealthState.LIVE
        assert result.consecutive_failures == 0
        assert result.quarantine_until_s == 0.0
        assert tuple(effect.kind for effect in effects) == CLEAR_EFFECTS
    else:
        assert result.state is HealthState.QUARANTINED
        assert result.quarantine_until_s == 800.0
        extra = (EffectKind.EMIT_METRIC,) if state is HealthState.PROBING else ()
        assert tuple(effect.kind for effect in effects) == SET_EFFECTS + extra


@pytest.mark.parametrize("at_s,due", [(149.0, False), (150.0, True), (200.0, True)])
def test_probe_interval(at_s: float, due: bool) -> None:
    """Интервал пробы проверяется включительно и не меняет запись."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED,
                              quarantine_until_s=200.0, last_probe_at_s=90.0)
    result, effects = transition(record, TransitionEvent(EventKind.PROBE_DUE, at_s), CONFIG)
    assert result is record
    assert tuple(effect.kind for effect in effects) == (
        (EffectKind.SCHEDULE_PROBE,) if due else ()
    )
    result, effects = transition(record, TransitionEvent(EventKind.PROBE_DUE, 200.0),
                                 replace(CONFIG, probe_interval_s=1000.0))
    assert result is record
    assert effects[0].kind is EffectKind.SCHEDULE_PROBE


def test_probe_lease_and_noops() -> None:
    """Аренда запускает пробу; лишние события не прерывают её и не открывают пару."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED,
                              consecutive_failures=5, quarantine_until_s=300.0)
    assert transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0), CONFIG) == (
        record, (),
    )
    record, effects = transition(record, TransitionEvent(EventKind.PROBE_LEASE_ACQUIRED, 20.0),
                                 CONFIG)
    assert record.state is HealthState.PROBING
    assert record.last_probe_at_s == 20.0
    assert record.version == 1
    assert effects == ()
    for kind in (EventKind.TRAFFIC_SUCCESS, EventKind.PROBE_DUE, EventKind.PROBE_LEASE_ACQUIRED):
        result, effects = transition(record, TransitionEvent(kind, 30.0), CONFIG)
        assert result is record
        assert effects == ()


@pytest.mark.parametrize("state", list(HealthState))
@pytest.mark.parametrize("kind", [EventKind.MANUAL_UNBAN, EventKind.CONFIG_OFF, EventKind.EPOCH_RESET])
def test_resets(state: HealthState, kind: EventKind) -> None:
    """Административные сбросы очищают карантин и корректно меняют эпоху."""
    record = PairHealthRecord(PAIR, state=state, consecutive_failures=3, epoch=7,
                              quarantine_until_s=0.0 if state is HealthState.LIVE else 300.0)
    result, effects = transition(record, TransitionEvent(kind, 10.0, epoch=7), CONFIG)
    assert result.state is HealthState.LIVE
    assert result.consecutive_failures == 0
    assert result.quarantine_until_s == 0.0
    assert result.epoch == 7 + int(kind is not EventKind.MANUAL_UNBAN)
    assert result.version == 1
    expected = () if state is HealthState.LIVE else (EffectKind.MIRROR_CACHE_CLEAR,)
    assert tuple(effect.kind for effect in effects) == expected + (EffectKind.PERSIST_CHECKPOINT,)


def test_success_versions_and_immutability() -> None:
    """Изменение серии увеличивает версию; повторный успех и пустая проба ничего не меняют."""
    record = PairHealthRecord(PAIR, consecutive_failures=2)
    event = TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0)
    result, effects = transition(record, event, CONFIG)
    assert record.consecutive_failures == 2
    assert result.consecutive_failures == 0
    assert result.version == 1
    assert effects == ()
    assert transition(result, event, CONFIG)[0] is result
    for state in HealthState:
        original = replace(result, state=state)
        assert transition(original, TransitionEvent(EventKind.PROBE_RESULT, 20.0), CONFIG) == (
            original, (),
        )
    with pytest.raises(FrozenInstanceError):
        setattr(record, "epoch", 10)
    with pytest.raises(FrozenInstanceError):
        setattr(event, "at_s", 20.0)


def test_random_100k_invariants() -> None:
    """Сто тысяч воспроизводимых событий сохраняют инварианты быстрее двух секунд."""
    rng = Random(42)
    kinds = tuple(EventKind)
    outcomes = tuple(Outcome)
    config = replace(CONFIG, failure_threshold=1)
    record = PairHealthRecord(PAIR)
    visited: set[HealthState] = set()
    started = perf_counter()
    for index in range(100_000):
        event = TransitionEvent(
            rng.choice(kinds), float(index), epoch=rng.choice((None, record.epoch, -1)),
            outcome=rng.choice(outcomes), retry_after_s=rng.choice((None, 0.0, 600.0)),
        )
        original = replace(record)
        config_before, event_before = replace(config), replace(event)
        result = transition(record, event, config)
        assert result == transition(record, event, config)
        assert record == original
        assert config == config_before and event == event_before
        updated, _ = result
        assert updated.version == record.version + int(updated != record)
        assert updated.consecutive_failures >= 0
        assert updated.quarantine_until_s >= 0.0
        assert updated.state is not HealthState.LIVE or updated.quarantine_until_s == 0.0
        visited.add(updated.state)
        record = updated
    elapsed = perf_counter() - started
    assert visited == set(HealthState)
    assert elapsed < 2.0, f"100 000 событий: {elapsed:.3f} с"
