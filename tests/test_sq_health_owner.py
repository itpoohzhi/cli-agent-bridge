from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace

import pytest

from core.sq_health_owner import PairHealthOwner
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_transition import EventKind, PairHealthRecord, TransitionEvent
from core.sq_types import ConfigSnapshot, EffectKind, HealthState, Outcome, PairKey, ProbeResult

def _config() -> ConfigSnapshot:
    """Включает политику с каноническими порогом и сроками."""
    return validate_policy_config({"enabled": True})

def _quarantine(owner: PairHealthOwner, pair: PairKey, epoch: int = 0) -> PairHealthRecord:
    """Доводит новую пару до порога пятью последовательными ошибками."""
    record = PairHealthRecord(pair)
    for at_s in range(5):
        record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_503, float(at_s), epoch)
    assert record.state is HealthState.QUARANTINED
    return record

def test_pair_isolation() -> None:
    """Два маршрута одного вида бэкенда и одной модели независимы."""
    owner = PairHealthOwner(_config())
    first, second = PairKey("model_a", "backend:route_1"), PairKey("model_a", "backend:route_2")
    second_before, _ = owner.record_traffic_success(second, 0.0, 0)
    _quarantine(owner, first)
    assert (owner.decide(first, 5.0, 0).allow, owner.decide(second, 5.0, 0).allow, owner.snapshot(second)) == (False, True, second_before)
    owner.acquire_probe(first, 304.0, 0)
    owner.apply_probe_result(ProbeResult(first, 0, Outcome.FAIL_TIMEOUT, 305.0))
    assert (owner.snapshot(second), owner.reconcile_expiries(604.999, 0, first),
            owner.reconcile_expiries(605.0, 1, first), owner.due_probes(605.0, 0)) == (second_before, (), (), (first,))
    kinds = {e.kind for e in owner.reconcile_expiries(605.0, 0, first)}
    exp = owner.decide(first, 605.0, 0)
    assert (EffectKind.MIRROR_CACHE_SET in kinds, exp.state, exp.allow) == (True, HealthState.QUARANTINED, False)
    owner.acquire_probe(first, 605.0, 0)
    recovered, probe_effects = owner.apply_probe_result(ProbeResult(first, 0, Outcome.SUCCESS, 606.0))
    assert (recovered.state, owner.decide(first, 606.0, 0).allow, EffectKind.MIRROR_CACHE_CLEAR in {e.kind for e in probe_effects},
            owner.reconcile_expiries(607.0, 0), owner.snapshot(second), owner.pair_count()) == (HealthState.LIVE, True, True, (), second_before, 2)

def _assert_probe_recovery(owner: PairHealthOwner, pair: PairKey, generation: int) -> None:
    """Проверяет захват пробы и восстановление пары после успешной пробы."""
    rec, _ = owner.acquire_probe(pair, 400.0, 7, recovery_generation=generation)
    dec = owner.decide(pair, 400.0, 7)
    assert (rec.state, rec.last_probe_at_s, dec.allow, dec.reason, owner.due_probes(900.0, 7),
            owner.reconcile_expiries(900.0, 7, pair)) == (HealthState.PROBING, 400.0, False, "probing", (), ())
    rec, effects = owner.apply_probe_result(ProbeResult(pair, 7, Outcome.SUCCESS, 401.0), rec.recovery_generation)
    assert (rec.state, rec.consecutive_failures, rec.quarantine_until_s, rec.recovery_generation, rec.samples,
            rec.window_incomplete_until_s, EffectKind.MIRROR_CACHE_CLEAR in {e.kind for e in effects},
            owner.decide(pair, 402.0, 7).reason) == (HealthState.LIVE, 0, 0.0, 1, (), 701.0, True, "live")

def test_sliding_deadline_and_probe_success() -> None:
    """Ошибки сдвигают срок, а успех пробы восстанавливает пару и зеркало."""
    owner, pair = PairHealthOwner(_config(), epoch=7), PairKey("model", "route")
    assert (_quarantine(owner, pair, 7).quarantine_until_s, owner.due_probes(299.0, 7)) == (304.0, ())
    record, effects = owner.record_traffic_failure(pair, Outcome.FAIL_429, 100.0, 7)
    assert (record.quarantine_until_s, EffectKind.MIRROR_CACHE_SET in {e.kind for e in effects}) == (400.0, True)
    assert (owner.due_probes(300.0, 7), owner.due_probes(303.999, 7),
            owner.due_probes(304.0, 7), owner.due_probes(400.0, 8)) == ((), (), (pair,), ())
    before = owner.snapshot(pair)
    assert (owner.decide(pair, 500.0, 7).reason, owner.snapshot(pair),
            owner.reconcile_expiries(399.999, 7, pair)) == ("quarantined", before, ())
    _assert_probe_recovery(owner, pair, record.recovery_generation)

@pytest.mark.parametrize("outcome", tuple(Outcome))
def test_outcome_matrix(outcome: Outcome) -> None:
    """Ошибки ведут к карантину, успех сбрасывает серию, а FAIL_TERMINAL не банит."""
    owner, pair = PairHealthOwner(_config()), PairKey("model", "route")
    record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_OTHER, 0.0, 0)
    if outcome is Outcome.SUCCESS:
        record, _ = owner.record_traffic_success(pair, 1.0, 0)
        expected: tuple[HealthState, int] = (HealthState.LIVE, 0)
    else:
        for at_s in range(1, 5):
            record, _ = owner.record_traffic_failure(pair, outcome, float(at_s), 0)
        expected = (HealthState.LIVE, 1) if outcome is Outcome.FAIL_TERMINAL else (HealthState.QUARANTINED, 5)
    assert (record.state, record.consecutive_failures) == expected
    assert record.last_outcome is outcome

def test_capacity_prefers_oldest_live() -> None:
    """При вставке 130 пар старый карантин переживает вытеснение доступных пар."""
    owner = PairHealthOwner(_config())
    protected = PairKey("model", "route_0")
    _quarantine(owner, protected)
    for index in range(1, 130):
        owner.record_traffic_success(PairKey("model", f"route_{index}"), float(index), 0)
        assert owner.pair_count() <= 128
    assert owner.pair_count() == 128
    assert owner.snapshot(protected) is not None
    assert all(owner.snapshot(PairKey("model", route)) is None for route in ("route_1", "route_2"))
    assert owner.snapshot(PairKey("model", "route_3")) is not None

@pytest.mark.parametrize("capacity", (2, 128))
@pytest.mark.parametrize("state", (HealthState.QUARANTINED, HealthState.PROBING))
def test_protected_capacity_rejects_new_pair(capacity: int, state: HealthState) -> None:
    """Переполнение сохраняет активные запреты и отклоняет несохранённую пару."""
    owner = PairHealthOwner(replace(_config(), max_pairs=capacity))
    pairs = tuple(PairKey("model", str(index)) for index in range(capacity))
    for pair in pairs:
        _quarantine(owner, pair)
        if state is HealthState.PROBING:
            owner.acquire_probe(pair, 304.0, 0)
    before = owner.snapshots()
    overflow = PairKey("model", "overflow")
    assert not owner.decide(overflow, 305.0, 0).allow
    owner.record_traffic_success(overflow, 305.0, 0)
    owner.record_traffic_failure(overflow, Outcome.FAIL_503, 306.0, 0)
    owner.restore_records((PairHealthRecord(overflow),))
    assert owner.snapshots() == before and owner.pair_count() == capacity
    assert owner.snapshot(overflow) is None
    decision = owner.decide(overflow, 307.0, 0)
    assert (decision.allow, decision.reason) == (False, "capacity_exhausted")
    assert all(not owner.decide(pair, 307.0, 0).allow for pair in pairs)
    owner.manual_unban(pairs[0], 308.0, 0)
    assert owner.decide(overflow, 309.0, 0).allow
    owner.record_traffic_success(overflow, 309.0, 0)
    assert owner.snapshot(pairs[0]) is None and owner.snapshot(overflow) is not None
    assert owner.pair_count() == capacity

def test_capacity_evicts_oldest_live_among_protected_records() -> None:
    """Возраст LIVE определяется вставкой, защищённые записи не вытесняются."""
    owner = PairHealthOwner(replace(_config(), max_pairs=4))
    quarantined, oldest, probing, newest, overflow = (PairKey("model", str(index)) for index in range(5))
    _quarantine(owner, quarantined)
    owner.record_traffic_success(oldest, 0.0, 0)
    _quarantine(owner, probing)
    owner.acquire_probe(probing, 304.0, 0)
    owner.record_traffic_success(newest, 305.0, 0)
    owner.record_traffic_success(oldest, 306.0, 0)
    owner.record_traffic_success(overflow, 307.0, 0)
    assert owner.snapshot(oldest) is None
    assert tuple(record.pair for record in owner.snapshots()) == (quarantined, probing, newest, overflow)
    assert not owner.decide(quarantined, 308.0, 0).allow
    assert not owner.decide(probing, 308.0, 0).allow

@pytest.mark.parametrize("state", (HealthState.QUARANTINED, HealthState.PROBING))
def test_config_shrink_preserves_protected_records(state: HealthState) -> None:
    """Невозможное уменьшение ёмкости отвергается до изменения состояния."""
    owner = PairHealthOwner(replace(_config(), max_pairs=2))
    for index in range(2):
        pair = PairKey("model", str(index))
        _quarantine(owner, pair)
        if state is HealthState.PROBING:
            owner.acquire_probe(pair, 304.0, 0)
    before = owner.snapshots()
    with pytest.raises(PolicyValidationError):
        owner.update_config(replace(_config(), max_pairs=1), 1, 305.0)
    assert owner.snapshots() == before and owner.pair_count() == 2
    assert owner.update_config(replace(_config(), enabled=False, max_pairs=1), 1, 306.0)
    assert owner.pair_count() == 1
    assert all(record.state is HealthState.LIVE for record in owner.snapshots())

def test_read_only_snapshots() -> None:
    """Снимки заморожены и сохраняют прежние значения после новых событий."""
    owner = PairHealthOwner(_config())
    pair = PairKey("model", "route")
    assert owner.snapshot(pair) is None
    owner.record_traffic_failure(pair, Outcome.FAIL_503, 0.0, 0)
    snapshots = owner.snapshots()
    assert isinstance(snapshots, tuple)
    record = snapshots[0]
    with pytest.raises(FrozenInstanceError):
        setattr(record, "consecutive_failures", 99)
    with pytest.raises(FrozenInstanceError):
        setattr(record.pair, "transport_id", "other")
    owner.record_traffic_failure(pair, Outcome.FAIL_503, 1.0, 0)
    owner.record_traffic_success(PairKey("model", "other"), 2.0, 0)
    assert len(snapshots) == record.consecutive_failures == 1
    current = owner.snapshot(pair)
    assert current is not None and current.consecutive_failures == 2
    assert owner.pair_count() == 2

def test_disable_resets_all_records_and_epoch() -> None:
    """Отключение очищает карантин и отвергает старые результаты проб."""
    owner = PairHealthOwner(_config())
    first, second = PairKey("model", "a"), PairKey("model", "b")
    _quarantine(owner, first)
    _quarantine(owner, second)
    owner.acquire_probe(second, 300.0, 0)
    effects = owner.update_config(replace(_config(), enabled=False), 10, 301.0)
    cleared = {effect.pair for effect in effects if effect.kind is EffectKind.MIRROR_CACHE_CLEAR}
    assert cleared == {first, second}
    assert all(record.state is HealthState.LIVE and record.epoch == 10 for record in owner.snapshots())
    decision = owner.decide(first, 302.0, 10)
    assert (decision.allow, decision.reason, decision.epoch) == (True, "disabled", 10)
    assert decision.state is HealthState.LIVE
    before = owner.snapshot(second)
    record, effects = owner.apply_probe_result(ProbeResult(second, 0, Outcome.FAIL_503, 303.0))
    assert record == before and effects == ()
    assert owner.due_probes(900.0, 10) == ()

def test_restore_and_config_shrink_are_bounded() -> None:
    """Восстановление и уменьшение лимита используют тот же порядок вытеснения."""
    owner = PairHealthOwner(_config())
    records = tuple(PairHealthRecord(PairKey("model", str(index))) for index in range(130))
    owner.restore_records(records)
    assert owner.pair_count() == 128
    assert owner.snapshot(records[0].pair) is None and owner.snapshot(records[1].pair) is None
    assert owner.update_config(replace(_config(), max_pairs=2), 5, 1.0) == ()
    assert tuple(record.pair for record in owner.snapshots()) == tuple(record.pair for record in records[-2:])
    assert all(record.epoch == 5 for record in owner.snapshots())
    owner.restore_records(records[:3])
    assert owner.pair_count() == 2
    assert tuple(record.pair for record in owner.snapshots()) == tuple(record.pair for record in records[1:3])

def test_retry_after_stale_result_and_manual_unban() -> None:
    """Рекомендация сервера сохраняется, чужая эпоха не меняет состояние."""
    owner = PairHealthOwner(_config())
    pair = PairKey("model", "route")
    _quarantine(owner, pair)
    record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_429, 10.0, 0, 600.0)
    assert record.quarantine_until_s == 610.0
    owner.acquire_probe(pair, 300.0, 0)
    before = owner.snapshot(pair)
    record, effects = owner.apply_probe_result(ProbeResult(pair, 1, Outcome.SUCCESS, 301.0))
    assert record == before and effects == ()
    record, _ = owner.apply_probe_result(ProbeResult(pair, 0, Outcome.FAIL_TRANSPORT, 302.0, retry_after_s=700.0, detail="сбой"))
    assert record.quarantine_until_s == 1002.0 and record.last_detail == "сбой"
    record, effects = owner.manual_unban(pair, 303.0, 0)
    assert record.state is HealthState.LIVE
    assert EffectKind.MIRROR_CACHE_CLEAR in {effect.kind for effect in effects}

def test_defaults_and_invalid_capacity() -> None:
    """По умолчанию политика отключена; нулевая ёмкость недопустима."""
    assert _config().min_samples == 4
    owner = PairHealthOwner()
    pair = PairKey("model", "route")
    decision = owner.decide(pair, 0.0, 3)
    assert (decision.allow, decision.reason, decision.epoch) == (True, "disabled", 3)
    assert owner.pair_count() == 0
    with pytest.raises(PolicyValidationError):
        PairHealthOwner(replace(_config(), max_pairs=0))
    with pytest.raises(PolicyValidationError):
        owner.update_config(replace(_config(), max_pairs=0), 4, 1.0)
    assert owner.decide(pair, 2.0, 3).reason == "disabled"

def test_concurrent_events_preserve_all_increments() -> None:
    """Параллельные события не теряют обновления общей записи."""
    owner = PairHealthOwner(replace(_config(), failure_threshold=1000))
    pair = PairKey("model", "route")
    def fail(index: int) -> None:
        """Применяет ошибку из рабочего потока."""
        owner.record_traffic_failure(pair, Outcome.FAIL_TIMEOUT, float(index), 0)
    with ThreadPoolExecutor(max_workers=8) as pool:
        tuple(pool.map(fail, range(200)))
    record = owner.snapshot(pair)
    assert record is not None and record.consecutive_failures == record.version == 200
    assert owner.pair_count() == 1

def test_disabling_live_pair_has_no_recovery_effects() -> None:
    """F-010: neither first disable nor disabled reload claims a recovery."""
    owner, pair = PairHealthOwner(_config()), PairKey("model", "healthy")
    owner.record_traffic_success(pair, 0.0, 0)
    disabled = replace(_config(), enabled=False)
    for epoch in (1, 2):
        effects = owner.update_config(disabled, epoch, float(epoch))
        assert all(e.kind is EffectKind.PERSIST_CHECKPOINT for e in effects)
        record = owner.snapshot(pair)
        assert record is not None and record.state is HealthState.LIVE
        assert record.recovery_generation == 1  # Reload must not reset LIVE again.

def test_expanded_window_waits_for_missing_history_to_expire() -> None:
    """F-015/AC3: expanded window reopens rate on FAILURE at 321.0 while SUCCESS stays LIVE."""
    config = replace(_config(), window_s=10.0)
    owner, pair = PairHealthOwner(config), PairKey("model", "expanded")
    for at_s in (0.0, 1.0, 2.0, 3.0, 20.0):
        owner.record_traffic_success(pair, at_s, 0)
    owner.update_config(replace(config, window_s=300.0), 1, 21.0)
    for at_s in (22.0, 23.0):
        owner.record_traffic_failure(pair, Outcome.FAIL_503, at_s, 1)
    record, _ = owner.record_traffic_success(pair, 24.0, 1)
    assert record.state is HealthState.LIVE and record.window_incomplete_until_s == 321.0
    for at_s in (318.0, 319.0, 320.0):
        record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_503, at_s, 1)
        assert record.state is HealthState.LIVE
    record, _ = owner.record_traffic_success(pair, 321.0, 1)
    assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 0.0)
    record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_503, 321.0, 1)
    assert (record.state, record.window_incomplete_until_s, record.consecutive_failures) == (HealthState.QUARANTINED, 0.0, 1)

def test_new_pair_marks_incomplete_window_and_blocks_four_fast_failures() -> None:
    """AC1: новая пара получает метку at_s + 300.0; 4 быстрых ошибки не карантинят, 5-я — да."""
    owner, pair = PairHealthOwner(_config()), PairKey("model", "fresh")
    for index in range(4):
        record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_503, 10.0 + index, 0)
        assert (record.state, record.window_incomplete_until_s) == (HealthState.LIVE, 310.0)
    record, _ = owner.record_traffic_failure(pair, Outcome.FAIL_503, 14.0, 0)
    assert (record.state, record.consecutive_failures) == (HealthState.QUARANTINED, 5)
    other = PairKey("model", "fresh_event")
    rec, _ = owner.apply_event(other, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 25.0, 0))
    assert (rec.state, rec.window_incomplete_until_s) == (HealthState.LIVE, 325.0)
