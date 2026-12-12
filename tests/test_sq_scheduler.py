"""Контракты ограничений, времени и физической изоляции планировщика проб."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError

import pytest

from core.sq_policy import DEFAULT_PROBE_DEADLINE_S, validate_policy_config
from core.sq_scheduler import ProbeIntent, ProbeLease, ProbeScheduler
from core.sq_types import PairKey


def pair(index: int) -> PairKey:
    """Создаёт независимую пару для детерминированных проверок."""
    return PairKey(f"model-{index}", "transport")


def test_saturation_and_pair_single_flight() -> None:
    """Очередь ограничена 128 намерениями, физические запуски ограничены 8."""
    scheduler = ProbeScheduler()
    accepted = [scheduler.enqueue(pair(i), i, 0.0) for i in range(150)]
    assert sum(accepted) == 128
    assert scheduler.stats() == (0, 128)
    leases: list[ProbeLease] = []
    for i in range(8):
        lease = scheduler.acquire_next(1.0)
        assert lease is not None
        assert (lease.pair, lease.epoch) == (pair(i), i)
        leases.append(lease)
    assert scheduler.acquire_next(1.0) is None
    assert scheduler.stats() == (8, 120)
    assert len({lease.pair for lease in leases}) == 8
    assert len({lease.lease_id for lease in leases}) == 8
    assert not scheduler.enqueue(pair(0), 999, 1.0)
    assert not scheduler.enqueue(pair(8), 999, 1.0)


def test_hung_lease_retained_until_matching_release() -> None:
    """Зависший запуск сохраняет пару и слот даже после смены эпохи."""
    scheduler = ProbeScheduler()
    assert scheduler.enqueue(pair(0), 1, 0.0)
    first = scheduler.acquire_next(0.0)
    assert first is not None
    assert first.deadline_s == DEFAULT_PROBE_DEADLINE_S == 45.0
    assert first.cleanup_deadline_s == 1.0
    cutoff = first.deadline_s + first.cleanup_deadline_s
    assert scheduler.reap_expired_and_hung(cutoff) == ((), ())
    dropped, hung = scheduler.reap_expired_and_hung(cutoff + 0.01)
    assert dropped == ()
    assert len(hung) == 1
    assert hung[0].hung
    assert hung[0].lease_id == first.lease_id
    assert scheduler.active_leases() == hung
    assert not scheduler.enqueue(pair(0), 2, cutoff + 0.01)
    for i in range(1, 9):
        assert scheduler.enqueue(pair(i), 1, cutoff + 0.01)
    for _ in range(7):
        assert scheduler.acquire_next(cutoff + 0.01) is not None
    assert scheduler.acquire_next(cutoff + 0.01) is None
    assert scheduler.stats() == (8, 1)
    assert scheduler.reap_expired_and_hung(cutoff + 0.02) == ((), ())
    assert scheduler.release(first.lease_id)
    assert scheduler.acquire_next(cutoff + 0.02) is not None
    assert scheduler.enqueue(pair(0), 2, cutoff + 0.02)
    assert not first.hung


def test_queue_timeout_strict_boundary_and_fifo() -> None:
    """Удаляются только намерения старше таймаута; порядок остальных сохранён."""
    scheduler = ProbeScheduler()
    for i, enqueued in enumerate((0.0, 10.0, 0.0, 20.0)):
        assert scheduler.enqueue(pair(i), i, enqueued)
    assert scheduler.reap_expired_and_hung(96.0) == ((), ())
    dropped, hung = scheduler.reap_expired_and_hung(96.01)
    assert [intent.pair for intent in dropped] == [pair(0), pair(2)]
    assert hung == ()
    assert [intent.pair for intent in scheduler.queued_intents()] == [pair(1), pair(3)]
    lease = scheduler.acquire_next(96.01)
    assert lease is not None
    assert lease.pair == pair(1)


def test_acquire_reaps_expired_intents_and_marks_hung_when_full() -> None:
    """Выдача очищает очередь и отмечает зависание даже при занятом лимите."""
    config = validate_policy_config({"max_concurrent_probes": 1})
    scheduler = ProbeScheduler(config)
    assert scheduler.enqueue(pair(0), 1, 0.0)
    assert scheduler.acquire_next(96.01) is None
    assert scheduler.stats() == (0, 0)
    assert scheduler.enqueue(pair(0), 1, 100.0)
    assert scheduler.acquire_next(100.0) is not None
    assert scheduler.enqueue(pair(1), 1, 100.0)
    assert scheduler.acquire_next(197.0) is None
    assert scheduler.stats() == (1, 0)
    assert scheduler.active_leases()[0].hung


def test_release_idempotency_and_stale_identifier() -> None:
    """Неверный или старый идентификатор не освобождает новый запуск пары."""
    scheduler = ProbeScheduler()
    assert not scheduler.release("unknown")
    assert scheduler.enqueue(pair(0), 1, 0.0)
    first = scheduler.acquire_next(0.0)
    assert first is not None
    assert not scheduler.release("wrong")
    assert scheduler.active_leases() == (first,)
    assert scheduler.release(first.lease_id)
    assert not scheduler.release(first.lease_id)
    assert scheduler.enqueue(pair(0), 2, 1.0)
    second = scheduler.acquire_next(1.0)
    assert second is not None
    assert second.lease_id != first.lease_id
    assert not scheduler.release(first.lease_id)
    assert scheduler.active_leases() == (second,)
    assert scheduler.release(second.lease_id)
    assert scheduler.stats() == (0, 0)


def test_configured_limits_and_deadlines() -> None:
    """Все эксплуатационные ограничения берутся из переданного снимка."""
    config = validate_policy_config({
        "max_concurrent_probes": 1,
        "max_probe_intents": 2,
        "queue_timeout_s": 3.0,
        "probe_deadline_s": 7.0,
        "probe_cleanup_s": 2.0,
    })
    scheduler = ProbeScheduler(config)
    assert scheduler.enqueue(pair(0), 42, 10.0)
    assert scheduler.enqueue(pair(1), 43, 10.0)
    assert not scheduler.enqueue(pair(2), 44, 10.0)
    lease = scheduler.acquire_next(11.0)
    assert lease is not None
    assert (lease.epoch, lease.started_at_s) == (42, 11.0)
    assert (lease.deadline_s, lease.cleanup_deadline_s) == (18.0, 2.0)
    assert scheduler.acquire_next(11.0) is None
    dropped, _ = scheduler.reap_expired_and_hung(13.01)
    assert len(dropped) == 1
    assert scheduler.reap_expired_and_hung(20.0) == ((), ())
    assert scheduler.reap_expired_and_hung(20.01)[1][0].hung


def test_snapshots_and_records_are_immutable() -> None:
    """Снимки и записи нельзя использовать для изменения состояния владельца."""
    scheduler = ProbeScheduler()
    assert scheduler.enqueue(pair(0), 1, 0.0)
    queued = scheduler.queued_intents()
    assert queued == (ProbeIntent(pair(0), 1, 0.0),)
    with pytest.raises(FrozenInstanceError):
        setattr(queued[0], "epoch", 2)
    lease = scheduler.acquire_next(1.0)
    assert lease is not None
    active = scheduler.active_leases()
    with pytest.raises(FrozenInstanceError):
        setattr(lease, "hung", True)
    assert scheduler.release(lease.lease_id)
    assert active == (lease,)
    assert len(queued) == 1


def test_concurrent_enqueue_acquire_and_release() -> None:
    """Конкурирующие потоки соблюдают дедупликацию и физический лимит."""
    scheduler = ProbeScheduler()
    with ThreadPoolExecutor(max_workers=16) as pool:
        accepted = list(pool.map(lambda i: scheduler.enqueue(pair(i % 16), 1, 0.0),
                                 range(256)))
        assert sum(accepted) == 16
        acquired = list(pool.map(lambda _: scheduler.acquire_next(1.0), range(32)))
        leases = [lease for lease in acquired if lease is not None]
        assert len(leases) == 8
        assert len({lease.pair for lease in leases}) == 8
        assert scheduler.stats() == (8, 8)
        ids = [lease.lease_id for lease in leases] * 2
        released = list(pool.map(scheduler.release, ids))
        assert sum(released) == 8
    assert scheduler.stats() == (0, 8)


@pytest.mark.parametrize("scope", ["pair", "transport", "all"])
def test_cancellation_retains_physical_lease_and_removes_stale_intents(scope: str) -> None:
    """VER-007: cancellation fences queued work without releasing running resources."""
    scheduler = ProbeScheduler()
    active, queued, other = pair(0), pair(1), PairKey("other", "other-transport")
    assert scheduler.enqueue(active, 1, 0.0, recovery_generation=4)
    lease = scheduler.acquire_next(0.0)
    assert lease is not None and lease.recovery_generation == 4
    assert scheduler.enqueue(queued, 1, 0.0, recovery_generation=4)
    assert scheduler.enqueue(other, 1, 0.0)
    if scope == "pair":
        assert scheduler.cancel_pair(active) == (lease,)
        assert scheduler.cancel_pair(queued) == ()
    elif scope == "transport":
        assert scheduler.cancel_transport("transport") == (lease,)
    else:
        assert scheduler.cancel_all() == (lease,)
    expected = () if scope == "all" else (ProbeIntent(other, 1, 0.0),)
    assert scheduler.queued_intents() == expected
    assert scheduler.active_leases() == (lease,)
    assert not scheduler.enqueue(active, 2, 1.0, recovery_generation=5)
    assert scheduler.release(lease.lease_id)
    assert scheduler.enqueue(queued, 2, 1.0, recovery_generation=5)
    if scope != "all":
        next_lease = scheduler.acquire_next(1.0)
        assert next_lease is not None and next_lease.pair == other
    fresh = scheduler.acquire_next(1.0)
    assert fresh is not None
    assert (fresh.pair, fresh.epoch, fresh.recovery_generation) == (queued, 2, 5)
    assert not scheduler.release(lease.lease_id)
    assert fresh in scheduler.active_leases()
