"""Peak-load contracts for slot waiting and overflow admission."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from threading import Event, Semaphore
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core import pool_wait_queue
from core.failover_config import MAX_UNCLAIMED_RELEASE_HISTORY, FailoverConfig, load_failover_config
from core.overflow_budget import OverflowBudgetManager, OverflowSnapshot
from core.pool_wait_queue import PoolWaitQueue, QueueWaitDecision

MODEL_A = "claude-haiku-5-5"
MODEL_B = "deepseek-v4.1-flash"
MODEL_C = "glm-5.3"
WAIT_S = 3.0


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> FailoverConfig:
    monkeypatch.delenv("BRIDGE_POOL_FAILOVER_CONFIG", raising=False)
    return load_failover_config()


def test_release_wakes_condition_without_polling(config: FailoverConfig) -> None:
    poll_s = 1.0
    queue = PoolWaitQueue(config, disconnect_poll_s=poll_s)
    parked = Event()
    wait = queue._changed.wait

    def observe_wait(timeout: float | None = None) -> bool:
        parked.set()
        assert wait(timeout)
        return True

    clock = SimpleNamespace(monotonic=Mock(side_effect=(100.0, 100.0, 101.0)))
    with (
        patch.object(pool_wait_queue, "time", clock),
        patch.object(queue._changed, "wait", side_effect=observe_wait) as waits,
        ThreadPoolExecutor(max_workers=1) as threads,
    ):
        waiter = threads.submit(
            queue.wait_for_slot, MODEL_A, lambda: False, max_wait_s=WAIT_S
        )
        assert parked.wait(WAIT_S)
        assert queue.depth("A") == 1
        assert not waiter.done()
        assert queue.wake_on_release(MODEL_B)
        assert waiter.result(timeout=WAIT_S).reason == "slot_released"
        waits.assert_called_once_with(timeout=poll_s)
    assert queue.depth("A") == 0


def test_one_release_admits_only_one_caller(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    marked, claimed = Event(), Event()
    m1 = queue.release_marker()

    def wait_second() -> QueueWaitDecision:
        m2 = queue.release_marker()
        marked.set()
        assert claimed.wait(WAIT_S)
        return queue.wait_for_slot(
            MODEL_B, lambda: False, max_wait_s=0.1, release_marker=m2
        )

    with (
        ThreadPoolExecutor(max_workers=1) as threads,
        patch.object(queue._changed, "wait", wraps=queue._changed.wait) as wait,
    ):
        second = threads.submit(wait_second)
        assert marked.wait(WAIT_S)
        assert not queue.wake_on_release(MODEL_C)
        assert queue.release_marker() > m1
        first = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=m1)
        assert first.admitted and first.reason == "slot_released"
        wait.assert_not_called()
        assert queue.depth("A") == 0
        claimed.set()
        assert second.result(timeout=WAIT_S).reason == "wait_timeout"
        wait.assert_called()


def test_newer_marker_preserves_older_credit(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    assert not queue.wake_on_release(MODEL_C)
    new = queue.wait_for_slot(MODEL_B, lambda: False, max_wait_s=0.01, release_marker=1)
    assert not new.admitted and new.reason == "wait_timeout"
    early = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=0)
    assert early.admitted and early.reason == "slot_released"


def test_zero_wait_does_not_enter_queue_or_consume_credit(
    config: FailoverConfig,
) -> None:
    queue = PoolWaitQueue(config)
    assert not queue.wake_on_release(MODEL_B)
    with patch.object(queue, "_enter", wraps=queue._enter) as enter:
        decision = queue.wait_for_slot(
            MODEL_A, lambda: False, max_wait_s=0.0, release_marker=0
        )
        enter.assert_not_called()
    assert not decision.admitted and decision.reason == "wait_timeout"
    assert queue.wait_for_slot(MODEL_A, lambda: False, release_marker=0).admitted


def test_release_prioritizes_c_then_b_over_earlier_a(config: FailoverConfig) -> None:
    classes = dict(config.queue_classes)
    classes["C"] = replace(classes["C"], max_depth=1)
    queue = PoolWaitQueue(replace(config, queue_classes=classes))
    marker = queue.release_marker()
    assert not queue.wake_on_release(MODEL_C)
    parked = Semaphore(0)
    wait = queue._changed.wait

    def observe_wait(timeout: float | None = None) -> bool:
        parked.release()
        return wait(timeout)

    with patch.object(queue._changed, "wait", side_effect=observe_wait):
        with ThreadPoolExecutor(max_workers=3) as threads:
            waiters = {}
            for name, model in (("A", MODEL_A), ("B", MODEL_B), ("C", MODEL_C)):
                waiters[name] = threads.submit(
                    queue.wait_for_slot, model, lambda: False, max_wait_s=WAIT_S
                )
                assert parked.acquire(timeout=WAIT_S)
                assert queue.depth(name) == 1

            full = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)
            assert not full.admitted and full.reason == "queue_full"
            for name, pending in (("C", ("A", "B")), ("B", ("A",)), ("A", ())):
                assert queue.wake_on_release(MODEL_A)
                decision = waiters[name].result(timeout=WAIT_S)
                assert decision.admitted and decision.queue_class == name
                assert all(queue.depth(other) == 1 for other in pending)


def test_disconnected_client_is_rejected_before_waiting(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    marker = queue.release_marker()
    assert not queue.wake_on_release(MODEL_B)
    disconnected = Mock(return_value=True)

    with patch.object(queue._changed, "wait", side_effect=AssertionError("waited")):
        decision = queue.wait_for_slot(MODEL_A, disconnected, release_marker=marker)

    disconnected.assert_called_once_with()
    assert not decision.admitted and decision.reason == "client_disconnected"
    assert queue.depth("A") == 0


@pytest.mark.parametrize("later", [True, False], ids=["persistent", "transient"])
def test_disconnect_wakes_waiter_before_thirty_second_cap(
    config: FailoverConfig, later: bool
) -> None:
    queue = PoolWaitQueue(config)
    assert config.queue_classes["C"].wait_cap_s == 30.0
    probe = Mock(side_effect=(False, True, later))
    with patch.object(queue._changed, "wait", wraps=queue._changed.wait) as wait:
        decision = queue.wait_for_slot(MODEL_C, probe)
        wait.assert_called()
    assert not decision.admitted and decision.reason == "client_disconnected"
    assert decision.waited_s < 1.0 and queue.depth("C") == 0


@pytest.mark.parametrize("parked", [True, False], ids=["parked", "late"])
def test_release_skips_expired_waiter_and_admits_live_caller(
    config: FailoverConfig, monkeypatch: pytest.MonkeyPatch, parked: bool
) -> None:
    queue = PoolWaitQueue(config, disconnect_poll_s=0.01)
    stalled, resume, marker = Event(), Event(), queue.release_marker()
    clock = SimpleNamespace(monotonic=monotonic)
    monkeypatch.setattr(pool_wait_queue, "time", clock)
    woken: list[bool] = []

    def stall_in_queue() -> bool:
        if queue.depth("C"):
            stalled.set()
            assert resume.wait(WAIT_S)
        return False

    def release_in_queue() -> bool:
        if queue.depth("A"):
            woken.append(queue.wake_on_release(MODEL_B))
        return False

    with ThreadPoolExecutor(max_workers=1) as threads:
        expired = threads.submit(
            queue.wait_for_slot, MODEL_C, stall_in_queue, max_wait_s=WAIT_S
        )
        assert stalled.wait(WAIT_S)
        clock.monotonic = lambda: monotonic() + WAIT_S
        if not parked:
            woken.append(queue.wake_on_release(MODEL_B))
        live = queue.wait_for_slot(MODEL_A, release_in_queue, release_marker=marker)
        assert live.reason == "slot_released" and woken == [parked]
        resume.set()
        late = expired.result(timeout=WAIT_S)
    assert not late.admitted and late.reason == "wait_timeout"


@pytest.mark.parametrize("depth", [1024, 10**20])
def test_release_history_is_bounded(config: FailoverConfig, depth: int) -> None:
    item = replace(config.queue_classes["A"], max_depth=depth)
    queue = PoolWaitQueue(replace(config, queue_classes={"A": item}))
    expected = 1024 if depth == 1024 else MAX_UNCLAIMED_RELEASE_HISTORY
    assert queue._unclaimed_release_seqs.maxlen == expected


def test_trip_requires_at_least_twenty_completions(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    for _ in range(19):
        queue.record_completion(MODEL_A, 7.0)
        assert not queue.tripped
    queue.record_completion(MODEL_A, 7.0)
    assert queue.tripped

    marker = queue.release_marker()
    assert not queue.wake_on_release(MODEL_A)
    decision = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)
    assert not decision.admitted and decision.reason == "queue_tripped"
    assert queue.wait_for_slot(MODEL_B, lambda: False, release_marker=marker).admitted
    third = queue.wait_for_slot(
        MODEL_C, lambda: False, max_wait_s=0.01, release_marker=marker
    )
    assert not third.admitted and third.reason == "wait_timeout"


def test_trip_requires_two_consecutive_samples_strictly_over_six(
    config: FailoverConfig,
) -> None:
    queue = PoolWaitQueue(
        replace(config, hysteresis=replace(config.hysteresis, ema_alpha=1.0))
    )
    for _ in range(19):
        queue.record_completion(MODEL_A, 6.0)
    for sample in (6.0, 6.5, 6.0, 6.5):
        queue.record_completion(MODEL_A, sample)
        assert not queue.tripped
    queue.record_completion(MODEL_A, 6.5)
    assert queue.tripped


@pytest.mark.parametrize(("sample", "still_tripped"), [(5.0, False), (5.125, True)])
def test_restore_needs_twenty_new_completions_and_s_eff_at_most_five(
    config: FailoverConfig, sample: float, still_tripped: bool
) -> None:
    queue = PoolWaitQueue(
        replace(config, hysteresis=replace(config.hysteresis, ema_alpha=1.0))
    )
    for _ in range(20):
        queue.record_completion(MODEL_A, 7.0)
    assert queue.tripped

    for _ in range(19):
        queue.record_completion(MODEL_A, 5.0)
        assert queue.tripped
    queue.record_completion(MODEL_A, sample)
    decision = queue.wait_for_slot(MODEL_A, lambda: False, max_wait_s=0.01)
    assert decision.s_eff_s == sample
    assert decision.tripped is still_tripped
    assert decision.reason == ("queue_tripped" if still_tripped else "wait_timeout")
    queue.record_completion(MODEL_A, 5.0)
    assert not queue.tripped


def test_ordinary_overflow_cannot_use_three_reserved_deepseek_slots(
    config: FailoverConfig,
) -> None:
    budget = OverflowBudgetManager(config.overflow)
    with ExitStack() as permits:
        for _ in range(2):
            ordinary = budget.try_acquire()
            assert ordinary is not None
            _ = permits.enter_context(ordinary)
        assert budget.try_acquire() is None

        for _ in range(3):
            reserved = budget.try_acquire(is_deepseek=True)
            assert reserved is not None
            _ = permits.enter_context(reserved)
        assert budget.snapshot() == OverflowSnapshot(5, 2, 5, 2)
        assert budget.try_acquire(is_deepseek=True) is None

    assert budget.snapshot() == OverflowSnapshot(5, 2, 0, 0)


def test_dual_hub_uses_ceil_and_floor_shares(config: FailoverConfig) -> None:
    first = OverflowBudgetManager(config.overflow, hub_index=0, active_hubs=2)
    second = OverflowBudgetManager(config.overflow, hub_index=1, active_hubs=2)
    assert first.snapshot() == OverflowSnapshot(3, 1, 0, 0)
    assert second.snapshot() == OverflowSnapshot(2, 1, 0, 0)
    for budget in (first, second):
        budget.update_topology(
            active_hubs=2, peer_idle_s=config.overflow.dual_hub_step_up_delay_s + 10.0
        )
    assert (first.snapshot().limit, second.snapshot().limit) == (3, 2)
    assert first.snapshot().limit + second.snapshot().limit <= 5
    for budget in (first, second):
        budget.update_topology(active_hubs=1, peer_idle_s=60.0)
        assert budget.snapshot().limit == 5


@pytest.mark.parametrize(("hub_index", "split_limit"), [(0, 3), (1, 2)])
def test_dual_hub_steps_up_only_after_sixty_idle_seconds(
    config: FailoverConfig, hub_index: int, split_limit: int
) -> None:
    budget = OverflowBudgetManager(config.overflow, hub_index=hub_index, active_hubs=2)
    budget.update_topology(active_hubs=1)
    assert budget.snapshot().limit == split_limit
    budget.update_topology(active_hubs=1, peer_idle_s=59.999)
    assert budget.snapshot().limit == split_limit
    budget.update_topology(active_hubs=1, peer_idle_s=60.0)
    assert budget.snapshot() == OverflowSnapshot(5, 2, 0, 0)
