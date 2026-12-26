"""Peak-load contracts for slot waiting and overflow admission."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from threading import Event, Semaphore
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core import pool_wait_queue
from core.failover_config import FailoverConfig, load_failover_config
from core.overflow_budget import OverflowBudgetManager, OverflowSnapshot
from core.pool_wait_queue import PoolWaitQueue

MODEL_A = "claude-haiku-5-5"
MODEL_B = "deepseek-v4.1-flash"
MODEL_C = "glm-5.3"
WAIT_S = 3.0


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> FailoverConfig:
    monkeypatch.delenv("BRIDGE_POOL_FAILOVER_CONFIG", raising=False)
    return load_failover_config()


def test_release_wakes_condition_without_polling(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    parked = Event()
    wait = queue._changed.wait

    def observe_wait(timeout: float | None = None) -> bool:
        parked.set()
        return wait(timeout)

    clock = SimpleNamespace(monotonic=Mock(side_effect=(100.0, 100.0, 101.0)))
    with (
        patch.object(pool_wait_queue, "time", clock),
        patch.object(
            queue._changed, "wait", side_effect=observe_wait
        ) as condition_wait,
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
        condition_wait.assert_called_once_with(timeout=WAIT_S)
    assert queue.depth("A") == 0


def test_release_marker_handles_release_before_waiter_registration(
    config: FailoverConfig,
) -> None:
    queue = PoolWaitQueue(config)
    before_attempt = queue.release_marker()
    assert not queue.wake_on_release(MODEL_B)
    after_release = queue.release_marker()
    assert after_release > before_attempt

    with patch.object(
        queue._changed, "wait", side_effect=AssertionError("unexpected wait")
    ):
        decision = queue.wait_for_slot(
            MODEL_A, lambda: False, release_marker=before_attempt
        )
    assert decision.admitted and decision.reason == "slot_released"
    assert queue.depth("A") == 0
    later = queue.wait_for_slot(
        MODEL_A, lambda: False, max_wait_s=0.0, release_marker=after_release
    )
    assert not later.admitted and later.reason == "wait_timeout"


def test_release_prioritizes_c_then_b_over_earlier_a(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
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
                    queue.wait_for_slot,
                    model,
                    lambda: False,
                    max_wait_s=WAIT_S,
                )
                assert parked.acquire(timeout=WAIT_S)
                assert queue.depth(name) == 1

            for name, pending in (("C", ("A", "B")), ("B", ("A",)), ("A", ())):
                assert queue.wake_on_release(MODEL_A)
                decision = waiters[name].result(timeout=WAIT_S)
                assert decision.admitted and decision.queue_class == name
                assert all(queue.depth(other) == 1 for other in pending)


def test_disconnected_client_is_rejected_before_waiting(config: FailoverConfig) -> None:
    queue = PoolWaitQueue(config)
    before_attempt = queue.release_marker()
    assert not queue.wake_on_release(MODEL_B)
    disconnected = Mock(return_value=True)

    with patch.object(
        queue._changed, "wait", side_effect=AssertionError("unexpected wait")
    ):
        decision = queue.wait_for_slot(
            MODEL_A, disconnected, release_marker=before_attempt
        )

    disconnected.assert_called_once_with()
    assert not decision.admitted and decision.reason == "client_disconnected"
    assert queue.depth("A") == 0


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
    for model in (MODEL_B, MODEL_C):
        assert queue.wait_for_slot(model, lambda: False, release_marker=marker).admitted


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


@pytest.mark.parametrize(
    ("twentieth_sample", "still_tripped"), [(5.0, False), (5.125, True)]
)
def test_restore_needs_twenty_new_completions_and_s_eff_at_most_five(
    config: FailoverConfig,
    twentieth_sample: float,
    still_tripped: bool,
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
    queue.record_completion(MODEL_A, twentieth_sample)
    decision = queue.wait_for_slot(MODEL_A, lambda: False, max_wait_s=0.0)
    assert decision.s_eff_s == twentieth_sample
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


@pytest.mark.parametrize(("hub_index", "split_limit"), [(0, 3), (1, 2)])
def test_dual_hub_steps_up_only_after_sixty_idle_seconds(
    config: FailoverConfig,
    hub_index: int,
    split_limit: int,
) -> None:
    budget = OverflowBudgetManager(config.overflow, hub_index=hub_index, active_hubs=2)
    budget.update_topology(active_hubs=1)
    assert budget.snapshot().limit == split_limit
    budget.update_topology(active_hubs=1, peer_idle_s=59.999)
    assert budget.snapshot().limit == split_limit
    budget.update_topology(active_hubs=1, peer_idle_s=60.0)
    assert budget.snapshot() == OverflowSnapshot(5, 2, 0, 0)
