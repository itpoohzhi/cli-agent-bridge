"""L1 unit tests for per-epoch early-stop terminal latch and bounded retired index."""

from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest

import core.agy_native_early_stop as mod
from core.agy_native_early_stop import (
    AGY_NATIVE_TOOL_EARLY_STOP_FLAG,
    DEFAULT_EARLY_STOP_MAX_ATTEMPTS,
    DEFAULT_RETIRED_EPOCH_CAPACITY,
    DEFAULT_RETIRED_EPOCH_TTL_S,
    NATIVE_TOOL_EARLY_STOP_ERR,
    EpochEarlyStopLatch,
    ctx_has_attachments,
    ctx_is_zero_canon,
    load_native_tool_early_stop_enabled,
    should_early_stop_native_tool,
)


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


@dataclass(frozen=True)
class _EarlyStopCase:
    enabled: bool
    emulate_tools: bool
    has_attachments: bool
    zero_canon: bool
    tool_calls: list[dict[str, str]] | None
    expected: bool
    is_terminal: bool = False


def test_defaults_and_backward_compatible_exports() -> None:
    assert DEFAULT_EARLY_STOP_MAX_ATTEMPTS == 2
    assert DEFAULT_RETIRED_EPOCH_CAPACITY == 4096
    assert DEFAULT_RETIRED_EPOCH_TTL_S == 600.0
    assert AGY_NATIVE_TOOL_EARLY_STOP_FLAG == "AGY_NATIVE_TOOL_EARLY_STOP_ENABLED"
    assert NATIVE_TOOL_EARLY_STOP_ERR == "native_tool_early_stop"
    expected = {
        "AGY_NATIVE_TOOL_EARLY_STOP_FLAG",
        "DEFAULT_EARLY_STOP_MAX_ATTEMPTS",
        "DEFAULT_RETIRED_EPOCH_CAPACITY",
        "DEFAULT_RETIRED_EPOCH_TTL_S",
        "EpochEarlyStopLatch",
        "NATIVE_TOOL_EARLY_STOP_ERR",
        "ctx_has_attachments",
        "ctx_is_zero_canon",
        "load_native_tool_early_stop_enabled",
        "should_early_stop_native_tool",
    }
    assert expected.issubset(set(mod.__all__))
    assert all(
        callable(fn)
        for fn in (
            ctx_has_attachments,
            ctx_is_zero_canon,
            load_native_tool_early_stop_enabled,
            should_early_stop_native_tool,
        )
    )


def test_constructor_validation() -> None:
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(max_attempts=0)
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(max_attempts=True)
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(retired_capacity=-1)
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(retired_capacity=False)
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(retired_ttl_s=-0.1)
    with pytest.raises(ValueError):
        EpochEarlyStopLatch(retired_ttl_s=float("nan"))


def test_max_attempts_two_latches_on_second_and_stays_latched() -> None:
    latch = EpochEarlyStopLatch(max_attempts=2, clock=_FakeClock())
    assert latch.is_latched("ep-1") is False
    assert latch.record_early_stop("ep-1") is False
    assert latch.is_latched("ep-1") is False
    assert latch.active_count() == 1
    assert latch.retired_count() == 0

    assert latch.record_early_stop("ep-1") is True
    assert latch.is_latched("ep-1") is True
    assert latch.record_early_stop("ep-1") is True
    assert latch.is_latched("ep-1") is True
    assert latch.active_count() == 1
    assert latch.retired_count() == 0


def test_active_latched_epoch_never_evicted_by_retired_churn_or_ttl() -> None:
    clock = _FakeClock(10.0)
    capacity = 8
    latch = EpochEarlyStopLatch(
        max_attempts=2,
        retired_capacity=capacity,
        retired_ttl_s=30.0,
        clock=clock,
    )
    assert latch.record_early_stop("active-pin") is False
    assert latch.record_early_stop("active-pin") is True
    assert latch.is_latched("active-pin") is True

    for idx in range(capacity + 10):
        key = f"churn-{idx}"
        assert latch.record_early_stop(key) is False
        assert latch.record_early_stop(key) is True
        latch.retire_epoch(key)
        clock.advance(5.0)

    clock.advance(1000.0)
    assert latch.is_latched("active-pin") is True
    assert latch.record_early_stop("active-pin") is True
    assert latch.active_count() == 1
    assert latch.retired_count() == 0


def test_retired_epoch_lru_eviction_on_capacity_overflow() -> None:
    clock = _FakeClock(50.0)
    latch = EpochEarlyStopLatch(
        max_attempts=2,
        retired_capacity=3,
        retired_ttl_s=600.0,
        clock=clock,
    )
    for key in ("e1", "e2", "e3"):
        latch.record_early_stop(key)
        latch.record_early_stop(key)
        latch.retire_epoch(key)
    assert latch.active_count() == 0
    assert latch.retired_count() == 3

    # Touch e1 so e2 becomes least recently used.
    assert latch.is_latched("e1") is True
    latch.record_early_stop("e4")
    latch.record_early_stop("e4")
    latch.retire_epoch("e4")

    assert latch.retired_count() == 3
    assert latch.is_latched("e2") is False
    assert latch.is_latched("e1") is True
    assert latch.is_latched("e3") is True
    assert latch.is_latched("e4") is True

    # Access order is now e1 -> e3 -> e4, so retiring e5 evicts e1.
    latch.retire_epoch("e5")
    assert latch.retired_count() == 3
    assert latch.is_latched("e1") is False
    assert latch.is_latched("e3") is True
    assert latch.is_latched("e4") is True
    assert latch.is_latched("e5") is True


def test_retired_epoch_ttl_eviction_via_injected_clock() -> None:
    clock = _FakeClock(100.0)
    latch = EpochEarlyStopLatch(
        max_attempts=2,
        retired_capacity=4,
        retired_ttl_s=60.0,
        clock=clock,
    )
    latch.record_early_stop("e1")
    latch.record_early_stop("e1")
    latch.retire_epoch("e1")

    clock.advance(30.0)
    latch.record_early_stop("e2")
    latch.record_early_stop("e2")
    latch.retire_epoch("e2")

    clock.advance(29.0)
    assert latch.is_latched("e1") is True
    assert latch.is_latched("e2") is True
    assert latch.retired_count() == 2

    clock.advance(1.0)
    assert latch.is_latched("e1") is False
    assert latch.is_latched("e2") is True
    assert latch.retired_count() == 1

    clock.advance(30.0)
    assert latch.is_latched("e2") is False
    assert latch.retired_count() == 0


def test_retired_epoch_blocks_late_record_until_expired() -> None:
    clock = _FakeClock(0.0)
    latch = EpochEarlyStopLatch(max_attempts=2, retired_capacity=4, retired_ttl_s=20.0, clock=clock)
    latch.record_early_stop("ep-late")
    latch.record_early_stop("ep-late")
    latch.retire_epoch("ep-late")

    clock.advance(10.0)
    assert latch.record_early_stop("ep-late") is True
    assert latch.active_count() == 0
    assert latch.retired_count() == 1

    clock.advance(10.0)
    assert latch.is_latched("ep-late") is False
    assert latch.record_early_stop("ep-late") is False
    assert latch.active_count() == 1
    assert latch.retired_count() == 0


def test_zero_capacity_and_zero_ttl_edges() -> None:
    clock = _FakeClock(0.0)
    zero_cap = EpochEarlyStopLatch(retired_capacity=0, retired_ttl_s=60.0, clock=clock)
    zero_cap.record_early_stop("a")
    zero_cap.record_early_stop("a")
    zero_cap.retire_epoch("a")
    assert (zero_cap.active_count(), zero_cap.retired_count(), zero_cap.is_latched("a")) == (0, 0, False)

    zero_ttl = EpochEarlyStopLatch(retired_capacity=4, retired_ttl_s=0.0, clock=clock)
    zero_ttl.record_early_stop("b")
    zero_ttl.record_early_stop("b")
    zero_ttl.retire_epoch("b")
    assert (zero_ttl.active_count(), zero_ttl.retired_count(), zero_ttl.is_latched("b")) == (0, 0, False)


def test_thread_safety_concurrent_records_and_retires() -> None:
    latch = EpochEarlyStopLatch(max_attempts=2, retired_capacity=16, retired_ttl_s=600.0, clock=_FakeClock(1.0))
    workers = 8
    barrier = threading.Barrier(workers)
    shared_results: list[bool] = []
    results_lock = threading.Lock()

    def _worker(tid: int) -> None:
        barrier.wait()
        res = latch.record_early_stop("shared-active")
        with results_lock:
            shared_results.append(res)
        for i in range(6):
            key = f"t{tid}-k{i}"
            latch.record_early_stop(key)
            latch.record_early_stop(key)
            latch.retire_epoch(key)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert shared_results.count(False) == 1
    assert shared_results.count(True) == workers - 1
    assert latch.is_latched("shared-active") is True
    assert latch.active_count() == 1
    assert latch.retired_count() == 16


_EARLY_STOP_CASES: tuple[_EarlyStopCase, ...] = (
    _EarlyStopCase(True, True, False, False, [{"name": "write_file"}], True),
    _EarlyStopCase(False, True, False, False, [{"name": "write_file"}], False),
    _EarlyStopCase(True, False, False, False, [{"name": "write_file"}], False),
    _EarlyStopCase(True, True, True, False, [{"name": "write_file"}], False),
    _EarlyStopCase(True, True, False, True, [{"name": "write_file"}], False),
    _EarlyStopCase(True, True, False, False, [], False),
    _EarlyStopCase(True, True, False, False, None, False),
    _EarlyStopCase(True, True, False, False, [{"name": "write_file"}], False, is_terminal=True),
)


@pytest.mark.parametrize("case", _EARLY_STOP_CASES)
def test_should_early_stop_native_tool_backward_compatibility(case: _EarlyStopCase) -> None:
    assert (
        should_early_stop_native_tool(
            enabled=case.enabled,
            emulate_tools=case.emulate_tools,
            has_attachments=case.has_attachments,
            zero_canon=case.zero_canon,
            tool_calls=case.tool_calls,
            is_terminal=case.is_terminal,
        )
        is case.expected
    )
