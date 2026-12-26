"""Граничные регрессии PoolWaitQueue: F-202, F-203, F-205 (часы и ожидание подменены)."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from core import pool_wait_queue
from core.failover_config import (
    MAX_UNCLAIMED_RELEASE_HISTORY,
    FailoverConfig,
    load_failover_config,
)
from core.pool_wait_queue import PoolWaitQueue, _Waiter

MODEL_A = "claude-haiku-5-5"
MODEL_C = "glm-5.3"
CAP_S = 0.05
SOURCE = Path(__file__).parent.parent / "config" / "pool_failover.yaml"

LoadConfig = Callable[[dict[str, int]], FailoverConfig]


class FakeTime:
    """Ручные часы: ожидание не спит, а сдвигает время и выполняет ``on_wait``."""

    def __init__(self) -> None:
        self.now: float = 0.0
        self.waits: list[float] = []
        self.on_wait: Callable[[], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        if self.on_wait is None:
            self.now += timeout
        else:
            self.on_wait()
        return False

    def queue(self, config: FailoverConfig, patcher: pytest.MonkeyPatch) -> PoolWaitQueue:
        queue = PoolWaitQueue(config)
        patcher.setattr(queue._changed, "wait", self.wait)
        return queue


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeTime:
    fake = FakeTime()
    monkeypatch.setattr(pool_wait_queue, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


@pytest.fixture
def load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LoadConfig:
    """Конфиг с ``disconnect_poll_s == wait_cap_s``, прошедший штатную валидацию."""

    def build(depths: dict[str, int]) -> FailoverConfig:
        document = yaml.safe_load(SOURCE.read_text(encoding="utf-8"))
        document["budgets"]["disconnect_poll_s"] = CAP_S
        for name, item in document["queue_classes"].items():
            item["wait_cap_s"] = CAP_S
            item["max_depth"] = depths.get(name, item["max_depth"])
        path = tmp_path / "pool_failover.yaml"
        _ = path.write_text(yaml.safe_dump(document), encoding="utf-8")
        monkeypatch.setenv("BRIDGE_POOL_FAILOVER_CONFIG", str(path))
        return load_failover_config()

    return build


def _enter_waiter(queue: PoolWaitQueue, queue_class: str, deadline: float) -> _Waiter:
    waiter = queue._enter(queue_class, None, deadline)
    assert isinstance(waiter, _Waiter)
    return waiter


@pytest.mark.parametrize(
    ("leaves", "reason"), [(True, "client_disconnected"), (False, "wait_timeout")]
)
def test_f202_single_wait_until_deadline_reports_disconnect(
    clock: FakeTime, load: LoadConfig, monkeypatch: pytest.MonkeyPatch, leaves: bool, reason: str
) -> None:
    queue = clock.queue(load({}), monkeypatch)
    probes: list[tuple[float, int]] = []

    def is_disconnected() -> bool:
        probes.append((clock.now, queue.depth("C")))
        return leaves and clock.now > 0

    decision = queue.wait_for_slot(MODEL_C, is_disconnected)

    assert (decision.admitted, decision.reason) == (False, reason)
    assert decision.waited_s == CAP_S and clock.waits == [CAP_S]
    # К финальной пробе просроченный ожидающий уже снят с очереди.
    assert probes == [(0.0, 0), (CAP_S, 0)]
    assert queue.depth("C") == 0
    assert not queue.wake_on_release(MODEL_A)


def test_f202_release_before_deadline_to_gone_client_is_handed_over(
    clock: FakeTime, load: LoadConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = clock.queue(load({}), monkeypatch)
    follower = _enter_waiter(queue, "A", deadline=1.0)
    marker = queue.release_marker()

    def release() -> None:
        clock.now = CAP_S / 2
        assert queue.wake_on_release(MODEL_A)
        assert not follower.granted

    clock.on_wait = release
    # Третья проба исчерпала бы Mock: итог после отключения не пересматривается.
    probe = Mock(side_effect=(False, True))
    decision = queue.wait_for_slot(MODEL_C, probe)

    assert (decision.admitted, decision.reason) == (False, "client_disconnected")
    assert probe.call_count == 2 and len(clock.waits) == 1
    assert follower.granted_at == CAP_S / 2
    assert queue.depth("C") == queue.depth("A") == 0
    assert queue.release_marker() == marker


def test_f203_history_covers_total_depth_of_all_classes(
    clock: FakeTime, load: LoadConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = clock.queue(load({"A": 1024, "B": 1, "C": 1}), monkeypatch)
    assert queue._unclaimed_release_seqs.maxlen == 1026
    marker = queue.release_marker()
    assert not any([queue.wake_on_release(MODEL_A) for _ in range(1025)])

    for _ in range(1025):
        claimed = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)
        assert claimed.admitted and claimed.reason == "slot_released"
    assert clock.waits == []

    extra = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)
    assert not extra.admitted and extra.reason == "wait_timeout"


def test_f203_huge_depth_is_capped_without_overflow(load: LoadConfig) -> None:
    config = load({})
    classes = {
        name: replace(item, max_depth=10**20) for name, item in config.queue_classes.items()
    }
    queue = PoolWaitQueue(replace(config, queue_classes=classes))
    assert queue._unclaimed_release_seqs.maxlen == MAX_UNCLAIMED_RELEASE_HISTORY == 3072


@pytest.mark.parametrize("with_marker", [True, False], ids=["marker", "depth"])
def test_f205_expired_waiter_blocks_neither_depth_nor_marker(
    clock: FakeTime, load: LoadConfig, monkeypatch: pytest.MonkeyPatch, with_marker: bool
) -> None:
    queue = clock.queue(load({"A": 1}), monkeypatch)
    marker = queue.release_marker() if with_marker else None
    assert not queue.wake_on_release(MODEL_C)
    stale = _enter_waiter(queue, "A", deadline=CAP_S)
    # Пока срок не вышел, ожидающий законно занимает глубину и блокирует метку.
    live = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)
    assert not live.admitted and live.reason == "queue_full"

    clock.now = CAP_S
    clock.on_wait = lambda: None if queue.wake_on_release(MODEL_C) else pytest.fail("no waiter")
    decision = queue.wait_for_slot(MODEL_A, lambda: False, release_marker=marker)

    assert decision.admitted and decision.reason == "slot_released"
    assert len(clock.waits) == (0 if with_marker else 1)
    assert not stale.granted and queue.depth("A") == 0
