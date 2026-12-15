from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from itertools import product
from random import Random
from time import perf_counter

import pytest

from core.sq_transition import (
    TRANSITION_TABLE, EventKind, PairHealthRecord, TransitionEvent, transition,
)
from core.sq_types import (
    ConfigSnapshot, Effect, EffectKind, HealthState, Outcome, OutcomeSample, PairKey,
)

PAIR = PairKey("model", "transport")
CONFIG = ConfigSnapshot(True, 5, 300.0, 60.0)
SET_EFFECTS = (EffectKind.PERSIST_CHECKPOINT, EffectKind.MIRROR_CACHE_SET)
CLEAR_EFFECTS = (EffectKind.PERSIST_CHECKPOINT, EffectKind.MIRROR_CACHE_CLEAR, EffectKind.EMIT_METRIC)

def _kinds(effects: tuple[Effect, ...]) -> tuple[EffectKind, ...]:
    return tuple(effect.kind for effect in effects)

def test_exhaustive_table() -> None:
    """Все 27 комбинаций явно присутствуют и исполняются без мутаций."""
    combinations = set(product(HealthState, EventKind))
    assert len(combinations) == 27 and set(TRANSITION_TABLE) == combinations
    for state, kind in combinations:
        record = PairHealthRecord(PAIR, state=state)
        event = TransitionEvent(kind, 10.0, outcome=Outcome.FAIL_503)
        result, effects = transition(record, event, CONFIG)
        assert result.pair == PAIR and result.version >= record.version
        assert isinstance(effects, tuple)
        assert transition(record, event, CONFIG) == (result, effects)
        assert record == PairHealthRecord(PAIR, state=state)

@pytest.mark.parametrize("state,kind", list(product(HealthState, EventKind)))
@pytest.mark.parametrize("epoch", [6, 8])
def test_stale_epoch(state: HealthState, kind: EventKind, epoch: int) -> None:
    """Любая несовпадающая эпоха блокирует даже сброс и административные события."""
    record = PairHealthRecord(PAIR, state=state, epoch=7)
    result, effects = transition(record, TransitionEvent(kind, 10.0, epoch=epoch), CONFIG)
    assert result is record and effects == ()

def test_sliding_deadline_and_recovery() -> None:
    """Пятая ошибка в неполном окне закрывает пару; новая сдвигает срок, успех открывает."""
    record = PairHealthRecord(PAIR)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 0.0, outcome=Outcome.FAIL_429, detail="перегрузка")
    effects: tuple[Effect, ...] = ()
    for index in range(1, 6):
        event = replace(event, at_s=float(index))
        record, effects = transition(record, event, CONFIG)
        expected = HealthState.LIVE if index < 5 else HealthState.QUARANTINED
        assert (record.consecutive_failures, record.version, record.state) == (index, index, expected)
    assert (record.quarantine_until_s, _kinds(effects)) == (305.0, SET_EFFECTS + (EffectKind.EMIT_METRIC,))
    record, effects = transition(record, replace(event, at_s=20.0), CONFIG)
    assert (record.quarantine_until_s, _kinds(effects), effects[1].ttl_s) == (320.0, SET_EFFECTS, 300.0)
    record, effects = transition(record, TransitionEvent(EventKind.PROBE_RESULT, 21.0, outcome=Outcome.SUCCESS), CONFIG)
    assert (record.state, record.consecutive_failures, record.quarantine_until_s,
            record.window_incomplete_until_s, _kinds(effects)) == (HealthState.LIVE, 0, 0.0, 321.0, CLEAR_EFFECTS)

@pytest.mark.parametrize("state", [HealthState.QUARANTINED, HealthState.PROBING])
@pytest.mark.parametrize("retry,deadline", [(None, 400.0), (600.0, 700.0), (0.0, 400.0)])
def test_failure_never_shortens_deadline(state: HealthState, retry: float | None, deadline: float) -> None:
    """Трафик сохраняет состояние пробы и учитывает больший Retry-After."""
    record = PairHealthRecord(PAIR, state=state, quarantine_until_s=400.0)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 100.0, retry_after_s=retry)
    result, effects = transition(record, event, CONFIG)
    assert result.state is state and result.quarantine_until_s == deadline
    assert _kinds(effects) == SET_EFFECTS
    assert all(effect.pair == PAIR and effect.at_s == 100.0 for effect in effects)
    result, _ = transition(result, replace(event, at_s=50.0), CONFIG)
    assert result.quarantine_until_s == deadline

@pytest.mark.parametrize("state", [HealthState.QUARANTINED, HealthState.PROBING])
@pytest.mark.parametrize("outcome", list(Outcome))
def test_probe_results(state: HealthState, outcome: Outcome) -> None:
    """Исходы пробы восстанавливают пару, сохраняют срок при FAIL_TERMINAL или продлевают."""
    record = PairHealthRecord(PAIR, state=state, consecutive_failures=5,
                              quarantine_until_s=400.0)
    event = TransitionEvent(EventKind.PROBE_RESULT, 200.0, outcome=outcome,
                            retry_after_s=600.0, detail="проба")
    result, effects = transition(record, event, CONFIG)
    extra = (EffectKind.EMIT_METRIC,) if state is HealthState.PROBING else ()
    if outcome is Outcome.SUCCESS:
        assert (result.last_outcome, result.last_detail, result.state,
                result.consecutive_failures, result.quarantine_until_s, _kinds(effects)) == (
            outcome, "проба", HealthState.LIVE, 0, 0.0, CLEAR_EFFECTS)
        return
    if outcome is Outcome.FAIL_TERMINAL:
        expected_until, expected_effects = 400.0, (EffectKind.PERSIST_CHECKPOINT,) + extra
    else:
        expected_until, expected_effects = 800.0, SET_EFFECTS + extra
    assert (result.last_outcome, result.last_detail, result.state,
            result.quarantine_until_s, _kinds(effects)) == (
        outcome, "проба", HealthState.QUARANTINED, expected_until, expected_effects)

@pytest.mark.parametrize("at_s,due", [(149.0, False), (150.0, True), (200.0, True)])
def test_probe_interval(at_s: float, due: bool) -> None:
    """AD-001: интервал пробы проверяется включительно и учитывает первый запуск при 0.0."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED,
                              quarantine_until_s=200.0, last_probe_at_s=90.0)
    result, effects = transition(record, TransitionEvent(EventKind.PROBE_DUE, at_s), CONFIG)
    assert result is record
    assert _kinds(effects) == ((EffectKind.SCHEDULE_PROBE,) if due else ())
    long_cfg = replace(CONFIG, probe_interval_s=1000.0)
    result, effects = transition(record, TransitionEvent(EventKind.PROBE_DUE, 200.0), long_cfg)
    assert result is record and effects == ()
    first = replace(record, last_probe_at_s=0.0)
    result, effects = transition(first, TransitionEvent(EventKind.PROBE_DUE, 200.0), long_cfg)
    assert result is first and _kinds(effects) == (EffectKind.SCHEDULE_PROBE,)

def test_probe_lease_and_noops() -> None:
    """D1-в: TRAFFIC_SUCCESS открывает QUARANTINED; аренда запускает пробу и отсекает дубли."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED, consecutive_failures=5,
                              quarantine_until_s=300.0, samples=(OutcomeSample(5.0, Outcome.FAIL_503),))
    recovered, effects = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0), CONFIG)
    assert (recovered.state, recovered.samples, recovered.recovery_generation,
            _kinds(effects)) == (HealthState.LIVE, (), 1, CLEAR_EFFECTS)
    probing, effects = transition(record, TransitionEvent(EventKind.PROBE_LEASE_ACQUIRED, 20.0), CONFIG)
    assert (probing.state, probing.last_probe_at_s, probing.version, effects) == (HealthState.PROBING, 20.0, 1, ())
    for kind in (EventKind.PROBE_DUE, EventKind.PROBE_LEASE_ACQUIRED):
        assert transition(probing, TransitionEvent(kind, 30.0), CONFIG) == (probing, ())

@pytest.mark.parametrize("state", list(HealthState))
@pytest.mark.parametrize("kind", [EventKind.MANUAL_UNBAN, EventKind.CONFIG_OFF, EventKind.EPOCH_RESET])
def test_resets(state: HealthState, kind: EventKind) -> None:
    """Административные сбросы очищают карантин, ставят метку неполного окна и меняют эпоху."""
    record = PairHealthRecord(PAIR, state=state, consecutive_failures=3, epoch=7,
                              quarantine_until_s=0.0 if state is HealthState.LIVE else 300.0)
    result, effects = transition(record, TransitionEvent(kind, 10.0, epoch=7), CONFIG)
    assert (result.state, result.consecutive_failures, result.quarantine_until_s,
            result.window_incomplete_until_s) == (HealthState.LIVE, 0, 0.0, 310.0)
    assert result.epoch == 7 + int(kind is not EventKind.MANUAL_UNBAN)
    assert result.version == 1 and result.recovery_generation == 1
    expected = (EffectKind.PERSIST_CHECKPOINT,) if state is HealthState.LIVE else CLEAR_EFFECTS
    assert _kinds(effects) == expected

def test_success_versions_and_immutability() -> None:
    """Успех сбрасывает серию и пополняет историю; пустая проба ничего не меняет."""
    record = PairHealthRecord(PAIR, consecutive_failures=2)
    event = TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0)
    result, effects = transition(record, event, CONFIG)
    assert (record.consecutive_failures, result.consecutive_failures, result.version,
            _kinds(effects)) == (2, 0, 1, (EffectKind.PERSIST_CHECKPOINT,))
    repeated, _ = transition(result, event, CONFIG)
    assert repeated.samples == result.samples + (OutcomeSample(10.0, Outcome.SUCCESS),)
    for state in HealthState:
        original = replace(result, state=state)
        assert transition(original, TransitionEvent(EventKind.PROBE_RESULT, 20.0), CONFIG) == (
            original, ())
    with pytest.raises(FrozenInstanceError):
        setattr(record, "epoch", 10)
    with pytest.raises(FrozenInstanceError):
        setattr(event, "at_s", 20.0)

def test_random_100k_invariants() -> None:
    """Сто тысяч воспроизводимых событий сохраняют инварианты быстрее двух секунд."""
    rng, kinds, outcomes = Random(42), tuple(EventKind), tuple(Outcome)
    config, record = replace(CONFIG, failure_threshold=1), PairHealthRecord(PAIR)
    visited: set[HealthState] = set()
    elapsed = 0.0
    for index in range(100_000):
        event = TransitionEvent(
            rng.choice(kinds), float(index), epoch=rng.choice((None, record.epoch, -1)),
            outcome=rng.choice(outcomes), retry_after_s=rng.choice((None, 0.0, 600.0)),
            recovery_generation=record.recovery_generation,
        )
        original, config_before, event_before = replace(record), replace(config), replace(event)
        started = perf_counter()  # Measure only both transition calls.
        result, repeated = transition(record, event, config), transition(record, event, config)
        elapsed += perf_counter() - started
        updated, _ = result
        assert (result, record, config, event, updated.version,
                updated.consecutive_failures >= 0, updated.quarantine_until_s >= 0.0) == (
            repeated, original, config_before, event_before,
            record.version + int(updated != record), True, True)
        assert updated.state is not HealthState.LIVE or updated.quarantine_until_s == 0.0
        visited.add(updated.state)
        record = updated
    assert visited == set(HealthState)
    assert elapsed < 2.0, f"100 000 событий: {elapsed:.3f} с"

def _assert_expiry_traffic_success(
    result: PairHealthRecord, effects: tuple[Effect, ...], is_live: bool, at_s: float,
) -> None:
    if is_live:
        assert (result.state, result.quarantine_until_s, result.recovery_generation, result.samples[-1],
                _kinds(effects)) == (HealthState.LIVE, 0.0, 2, OutcomeSample(at_s, Outcome.SUCCESS), (EffectKind.PERSIST_CHECKPOINT,))
        return
    assert (result.state, result.quarantine_until_s, result.quarantine_started_at_s,
            result.samples, result.consecutive_failures, result.window_incomplete_until_s,
            result.version, result.recovery_generation, _kinds(effects)) == (
        HealthState.LIVE, 0.0, 0.0, (), 0, at_s + CONFIG.window_s, 9, 3, CLEAR_EFFECTS)

@pytest.mark.parametrize("state", tuple(HealthState))
@pytest.mark.parametrize("at_s", (299.999, 300.0, 300.001))
@pytest.mark.parametrize("kind", (EventKind.QUARANTINE_EXPIRED, EventKind.TRAFFIC_SUCCESS))
def test_expiry_matrix(state: HealthState, at_s: float, kind: EventKind) -> None:
    """OPEN-01/D1-в: истечение держит QUARANTINED; TRAFFIC_SUCCESS сразу открывает пару."""
    is_live = state is HealthState.LIVE
    until, started = (0.0, 0.0) if is_live else (300.0, 10.0)
    record = PairHealthRecord(
        PAIR, state=state, consecutive_failures=3, version=8, recovery_generation=2,
        quarantine_until_s=until, quarantine_started_at_s=started,
        samples=(OutcomeSample(10.0, Outcome.FAIL_503),), window_incomplete_until_s=310.0,
    )
    event = TransitionEvent(kind, at_s)
    result, effects = transition(record, event, CONFIG)
    if kind is EventKind.TRAFFIC_SUCCESS:
        _assert_expiry_traffic_success(result, effects, is_live, at_s)
        return
    if state is HealthState.QUARANTINED and at_s >= 300.0:
        assert (result.state, result.quarantine_until_s, result.last_detail, result.version,
                result.recovery_generation, _kinds(effects),
                transition(result, event, CONFIG)) == (
            HealthState.QUARANTINED, 300.0, "quarantine_expired", 9, 2, SET_EFFECTS, (result, ()))
        return
    assert (result is record, effects) == (True, ())

@pytest.mark.parametrize("kind", (EventKind.PROBE_LEASE_ACQUIRED, EventKind.PROBE_RESULT))
@pytest.mark.parametrize("generation", (None, 0, 1, 3))
def test_stale_recovery_generation(kind: EventKind, generation: int | None) -> None:
    """VER-007: old or untagged work cannot affect a newly quarantined generation."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED, epoch=7,
                              quarantine_until_s=400.0, recovery_generation=2)
    event = TransitionEvent(kind, 200.0, epoch=7, outcome=Outcome.FAIL_503,
                            recovery_generation=generation)
    assert transition(record, event, CONFIG) == (record, ())
    current, _ = transition(record, replace(event, recovery_generation=2), CONFIG)
    assert current.state is (HealthState.PROBING if kind is EventKind.PROBE_LEASE_ACQUIRED
                             else HealthState.QUARANTINED)
    assert current.version == 1

def test_sparse_streak_and_old_result_after_requarantine() -> None:
    """VER-001/007: sparse failures retain the fallback, recovery fences an old probe."""
    record = PairHealthRecord(PAIR)
    states: list[HealthState] = []
    for at_s in (0.0, 301.0, 602.0, 903.0, 1204.0):
        record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503), CONFIG)
        states.append(record.state)
    assert (states, record.consecutive_failures, len(record.samples)) == ([HealthState.LIVE] * 4 + [HealthState.QUARANTINED], 5, 1)
    old = TransitionEvent(EventKind.PROBE_RESULT, 1510.0, outcome=Outcome.FAIL_TIMEOUT, recovery_generation=0)
    record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 1504.0), CONFIG)
    assert (record.state, record.recovery_generation, record.window_incomplete_until_s) == (HealthState.LIVE, 1, 1804.0)
    for at_s in (1505.0, 1506.0, 1507.0, 1508.0):
        record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503), CONFIG)
        assert record.state is HealthState.LIVE
    record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 1509.0, outcome=Outcome.FAIL_503), CONFIG)
    assert (record.state, transition(record, replace(old, at_s=1510.0), CONFIG)) == (HealthState.QUARANTINED, (record, ()))
    current, _ = transition(record, TransitionEvent(EventKind.PROBE_LEASE_ACQUIRED, 1510.0, recovery_generation=1), CONFIG)
    recovered, effects = transition(current, replace(old, at_s=1511.0, outcome=Outcome.SUCCESS, recovery_generation=1), CONFIG)
    assert (current.state, recovered.state, recovered.recovery_generation, _kinds(effects)) == (
        HealthState.PROBING, HealthState.LIVE, 2, CLEAR_EFFECTS)

def test_traffic_success_recovers_during_probing() -> None:
    """D1-в: TRAFFIC_SUCCESS во время PROBING сразу открывает пару и отсекает старую пробу."""
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED, quarantine_until_s=300.0, recovery_generation=2)
    record, _ = transition(record, TransitionEvent(EventKind.PROBE_LEASE_ACQUIRED, 300.0, recovery_generation=2), CONFIG)
    assert record.state is HealthState.PROBING
    record, effects = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 301.0), CONFIG)
    assert (record.state, record.recovery_generation, record.quarantine_until_s, record.quarantine_started_at_s,
            record.window_incomplete_until_s) == (HealthState.LIVE, 3, 0.0, 0.0, 601.0)
    assert _kinds(effects) == CLEAR_EFFECTS
    assert transition(record, TransitionEvent(EventKind.PROBE_RESULT, 302.0, outcome=Outcome.FAIL_429, recovery_generation=2), CONFIG) == (record, ())

def test_new_pair_full_window_and_streak_fallback() -> None:
    """AC1/AC2: первое TRAFFIC-событие ставит at_s+window_s; 4 ошибки LIVE, 5-я QUARANTINED; reset обновляет метку."""
    ok_first, _ = transition(PairHealthRecord(PAIR), TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0), CONFIG)
    assert (ok_first.state, ok_first.window_incomplete_until_s) == (HealthState.LIVE, 310.0)
    record = PairHealthRecord(PAIR)
    for at_s in (10.0, 11.0, 12.0, 13.0):
        record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503), CONFIG)
        assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 310.0)
    record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 14.0, outcome=Outcome.FAIL_503), CONFIG)
    assert (record.state, record.consecutive_failures, record.quarantine_until_s) == (HealthState.QUARANTINED, 5, 314.0)
    recovered, effects = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 50.0), CONFIG)
    assert (recovered.state, recovered.samples, recovered.window_incomplete_until_s, _kinds(effects)) == (
        HealthState.LIVE, (), 350.0, CLEAR_EFFECTS)

def test_full_window_boundary_success_never_quarantines_but_failure_does() -> None:
    """AC3: на границе полного окна FAILURE (>25%) даёт QUARANTINED, а SUCCESS остаётся LIVE."""
    record, _ = transition(PairHealthRecord(PAIR), TransitionEvent(EventKind.TRAFFIC_SUCCESS, 10.0), CONFIG)
    for at_s in (307.0, 308.0, 309.0):
        record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503), CONFIG)
        assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 310.0)
    early, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 309.999, outcome=Outcome.FAIL_503), CONFIG)
    assert (early.state, early.window_incomplete_until_s, early.consecutive_failures) == (HealthState.LIVE, 310.0, 4)
    on_ok, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 310.0), CONFIG)
    assert (on_ok.state, on_ok.window_incomplete_until_s, on_ok.consecutive_failures) == (HealthState.LIVE, 0.0, 0)
    on_fail, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 310.0, outcome=Outcome.FAIL_503), CONFIG)
    assert (on_fail.state, on_fail.window_incomplete_until_s, on_fail.consecutive_failures) == (HealthState.QUARANTINED, 0.0, 4)
