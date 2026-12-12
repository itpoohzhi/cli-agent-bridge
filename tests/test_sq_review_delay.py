"""Тесты read-only расчёта Retry-After в PairHealthOwner."""

import math
from dataclasses import replace

from core.sq_health_owner import PairHealthOwner
from core.sq_policy import validate_policy_config
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, PairKey

NOW_S = 1_700_000_000.0


def _enabled_config() -> ConfigSnapshot:
    """Возвращает валидную SSOT-конфигурацию со включённым карантином."""
    return replace(validate_policy_config(None), enabled=True)


def _make_record(
    pair: PairKey,
    state: HealthState,
    quarantine_until_s: float = 0.0,
    last_probe_at_s: float = 0.0,
    consecutive_failures: int = 0,
) -> PairHealthRecord:
    """Создаёт снимок записи с заданными полями wall-clock шкалы."""
    return replace(
        PairHealthRecord(pair=pair, epoch=0),
        state=state,
        quarantine_until_s=quarantine_until_s,
        last_probe_at_s=last_probe_at_s,
        consecutive_failures=consecutive_failures,
    )


def test_quarantined_ceiling_delay() -> None:
    """Округляет остаток quarantine_until_s вверх до целых секунд."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair = PairKey("backend-a", "model-a")
    owner.restore_records(
        (_make_record(pair, HealthState.QUARANTINED, quarantine_until_s=NOW_S + 42.1),)
    )
    assert owner.next_review_after_s(pair, NOW_S) == 43


def test_last_probe_interval_earlier_than_quarantine() -> None:
    """Учитывает last_probe_at_s + probe_interval_s, если он раньше карантина."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair = PairKey("backend-a", "model-a")
    last_probe = NOW_S - (cfg.probe_interval_s - 25.2)
    owner.restore_records(
        (
            _make_record(
                pair,
                HealthState.QUARANTINED,
                quarantine_until_s=NOW_S + 200.0,
                last_probe_at_s=last_probe,
            ),
        )
    )
    assert owner.next_review_after_s(pair, NOW_S) == 26


def test_active_probing_uses_deadline_plus_cleanup() -> None:
    """Для PROBING учитывает срок активной пробы deadline + cleanup."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair = PairKey("backend-a", "model-a")
    probe_window = cfg.probe_deadline_s + cfg.probe_cleanup_s
    elapsed = min(0.5, probe_window / 2.0)
    last_probe = NOW_S - elapsed
    owner.restore_records(
        (
            _make_record(
                pair,
                HealthState.PROBING,
                quarantine_until_s=NOW_S + cfg.probe_interval_s,
                last_probe_at_s=last_probe,
            ),
        )
    )
    cap = max(1, math.ceil(cfg.probe_interval_s))
    expected = min(cap, max(1, math.ceil(probe_window - elapsed)))
    assert owner.next_review_after_s(pair, NOW_S) == expected


def test_overdue_clamps_to_one_second() -> None:
    """Просроченный срок пересмотра ограничивается снизу одной секундой."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair_eq = PairKey("backend-a", "model-eq")
    pair_past = PairKey("backend-a", "model-past")
    pair_probe = PairKey("backend-a", "model-probe")
    probe_window = cfg.probe_deadline_s + cfg.probe_cleanup_s
    owner.restore_records(
        (
            _make_record(pair_eq, HealthState.QUARANTINED, quarantine_until_s=NOW_S),
            _make_record(
                pair_past, HealthState.QUARANTINED, quarantine_until_s=NOW_S - 15.7
            ),
            _make_record(
                pair_probe,
                HealthState.PROBING,
                quarantine_until_s=NOW_S + cfg.probe_interval_s,
                last_probe_at_s=NOW_S - probe_window - 5.0,
            ),
        )
    )
    assert owner.next_review_after_s(pair_eq, NOW_S) == 1
    assert owner.next_review_after_s(pair_past, NOW_S) == 1
    assert owner.next_review_after_s(pair_probe, NOW_S) == 1


def test_excessive_delay_clamps_to_probe_interval_ssot() -> None:
    """Сверхдлинный срок ограничивается сверху значением ceil(probe_interval_s)."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair = PairKey("backend-a", "model-a")
    owner.restore_records(
        (
            _make_record(
                pair, HealthState.QUARANTINED, quarantine_until_s=NOW_S + 9999.0
            ),
        )
    )
    expected_cap = max(1, math.ceil(cfg.probe_interval_s))
    assert owner.next_review_after_s(pair, NOW_S) == expected_cap


def test_missing_live_incomplete_and_non_finite_fallback() -> None:
    """Отсутствующая, LIVE, неполная запись и non-finite время дают fallback."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    expected_cap = max(1, math.ceil(cfg.probe_interval_s))
    missing = PairKey("backend-x", "model-x")
    live_pair = PairKey("backend-a", "model-live")
    incomplete = PairKey("backend-a", "model-empty")
    valid = PairKey("backend-a", "model-valid")
    owner.restore_records(
        (
            _make_record(live_pair, HealthState.LIVE),
            _make_record(incomplete, HealthState.QUARANTINED),
            _make_record(
                valid, HealthState.QUARANTINED, quarantine_until_s=NOW_S + 15.0
            ),
        )
    )
    assert owner.next_review_after_s(missing, NOW_S) == expected_cap
    assert owner.next_review_after_s(live_pair, NOW_S) == expected_cap
    assert owner.next_review_after_s(incomplete, NOW_S) == expected_cap
    assert owner.next_review_after_s(valid, float("nan")) == expected_cap
    assert owner.next_review_after_s(valid, float("inf")) == expected_cap

    disabled_owner = PairHealthOwner(replace(cfg, enabled=False))
    assert disabled_owner.next_review_after_s(valid, NOW_S) == 1
    assert disabled_owner.min_review_after_s([valid], NOW_S) == 1


def test_min_review_after_s_aggregates_non_live_pairs() -> None:
    """Агрегат выбирает минимум только по присутствующим не-LIVE парам."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    expected_cap = max(1, math.ceil(cfg.probe_interval_s))
    aggregate = PairKey("backend-a", "all")
    actual = PairKey("backend-a", "model-a")
    live_pair = PairKey("backend-b", "model-b")
    missing = PairKey("backend-c", "model-c")
    owner.restore_records(
        (
            _make_record(
                aggregate, HealthState.QUARANTINED, quarantine_until_s=NOW_S + 80.0
            ),
            _make_record(
                actual, HealthState.QUARANTINED, quarantine_until_s=NOW_S + 19.2
            ),
            _make_record(live_pair, HealthState.LIVE),
        )
    )
    assert owner.min_review_after_s([aggregate, actual], NOW_S) == 20
    assert (
        owner.min_review_after_s([live_pair, missing, aggregate, actual], NOW_S) == 20
    )
    assert owner.min_review_after_s((p for p in (aggregate, actual)), NOW_S) == 20
    assert owner.min_review_after_s([live_pair, missing], NOW_S) == expected_cap
    assert owner.min_review_after_s([], NOW_S) == expected_cap


def test_read_only_guarantee_does_not_mutate_state() -> None:
    """50 вызовов расчёта не изменяют снимок, окно, счётчики и число пар."""
    cfg = _enabled_config()
    owner = PairHealthOwner(cfg)
    pair_q = PairKey("backend-a", "model-a")
    pair_p = PairKey("backend-a", "model-b")
    owner.restore_records(
        (
            _make_record(
                pair_q,
                HealthState.QUARANTINED,
                quarantine_until_s=NOW_S + 42.1,
                last_probe_at_s=NOW_S - 10.0,
                consecutive_failures=3,
            ),
            _make_record(
                pair_p,
                HealthState.PROBING,
                quarantine_until_s=NOW_S + 120.0,
                last_probe_at_s=NOW_S - 1.0,
                consecutive_failures=2,
            ),
        )
    )
    before_q = owner.snapshot(pair_q)
    before_p = owner.snapshot(pair_p)
    assert before_q is not None
    assert before_p is not None
    before_all = owner.snapshots()
    before_count = owner.pair_count()
    before_samples_q = before_q.samples
    before_failures_q = before_q.consecutive_failures

    for step in range(50):
        ts = NOW_S + step * 50.0
        assert owner.next_review_after_s(pair_q, ts) >= 1
        assert owner.min_review_after_s([pair_q, pair_p], ts) >= 1

    after_q = owner.snapshot(pair_q)
    after_p = owner.snapshot(pair_p)
    assert after_q == before_q
    assert after_p == before_p
    assert after_q is not None
    assert after_q.samples == before_samples_q
    assert after_q.consecutive_failures == before_failures_q
    assert owner.snapshots() == before_all
    assert owner.pair_count() == before_count
