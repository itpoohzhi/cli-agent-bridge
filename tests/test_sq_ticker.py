from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from core import sq_composition
from core.quarantine_v2_format import start_bridge_tracker
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_probe_contract import ProbeTarget, ProbeUnavailable
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import (
    SqPaths,
    Stoppable,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

PAIR = PairKey("ticker-model", "ticker-route")


@pytest.fixture
def runtime(
    sq_isolation: SqPaths,
    sq_runtimes: list[Stoppable],
    sq_publish_config: Callable[[object], Path],
) -> SlidingQuarantineRuntime:
    sq_publish_config(
        {
            "sliding_quarantine": {
                "enabled": True,
                "failure_threshold": 1,
                "probe_interval_s": 0.0,
                "tick_interval_s": 0.01,
                "ticker_join_timeout_s": 1.0,
            }
        }
    )
    result = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    sq_runtimes.append(result)
    return result


class Probe:
    def __init__(self, *, blocked: bool = False, raises: bool = False) -> None:
        self.entered, self.finished = Event(), Event()
        self.blocked, self.raises = blocked, raises
        self.calls = 0

    def ready(self, target: ProbeTarget) -> bool:
        return True

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        self.calls += 1
        self.entered.set()
        if self.blocked:
            try:
                assert target.cancel_event.wait(2), "probe cancellation missing"
                raise ProbeUnavailable("probe_cancelled")
            finally:
                self.finished.set()
        if self.raises and self.calls == 1:
            raise OSError("synthetic probe failure")
        self.finished.set()
        return ProbeResult(target.pair, target.epoch, Outcome.SUCCESS, now_s)


def assert_stopped(runtime: SlidingQuarantineRuntime) -> None:
    runtime.stop()
    worker = runtime.lifecycle.thread
    assert worker is not None and not worker.is_alive()
    assert runtime.lifecycle.shutdown_complete
    assert runtime.scheduler.active_leases() == ()


def test_v1_facade_starts_automatic_ticks(
    runtime: SlidingQuarantineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-005: v1 startup owns SQ even without an optional v2 ticker."""
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_ENABLED", "false")
    monkeypatch.setattr(sq_composition, "_runtime", runtime)
    probe = Probe()
    runtime.register_transport(PAIR.transport_id, "other", probe)
    runtime.record_outcome(PAIR, Outcome.FAIL_429)
    start_bridge_tracker(object(), SimpleNamespace(drain_started=Event()))
    assert probe.finished.wait(2), "facade did not dispatch an automatic probe"
    deadline = time.monotonic() + 2
    while not runtime.decide_route(PAIR.model_id, PAIR.transport_id).allow:
        assert time.monotonic() < deadline, "probe success was not applied"
        Event().wait(0.01)
    assert_stopped(runtime)
    record = runtime.owner.snapshot(PAIR)
    assert record is not None and record.state is HealthState.LIVE


def test_start_is_idempotent(runtime: SlidingQuarantineRuntime) -> None:
    """VER-005: repeated starts retain the same single worker."""
    runtime.start()
    worker = runtime.lifecycle.thread
    for _ in range(8):
        runtime.start()
        assert runtime.lifecycle.thread is worker
    assert worker is not None and worker.daemon and worker.is_alive()
    assert sum(t is worker for t in threading.enumerate()) == 1
    assert_stopped(runtime)


def test_disabled_start_enables_without_restart(
    runtime: SlidingQuarantineRuntime,
    sq_publish_config: Callable[[object], Path],
    sq_isolation: SqPaths,
) -> None:
    """VER-005: configuration-only ticks discover a dynamic enablement."""
    config = {
        "enabled": False,
        "failure_threshold": 1,
        "probe_interval_s": 0.0,
        "tick_interval_s": 0.01,
    }
    sq_publish_config({"sliding_quarantine": config})
    runtime.start()
    worker = runtime.lifecycle.thread
    assert not runtime.is_enabled()
    assert not sq_isolation.checkpoint.exists()
    enabled = Event()
    original_tick = runtime.tick

    def observe_tick(now_s: float | None = None) -> int:
        count = original_tick(now_s)
        if runtime.is_enabled():
            enabled.set()
        return count

    # Observe the real ticker; never invoke tick from this test.
    runtime.tick = observe_tick
    probe = Probe()
    runtime.register_transport(PAIR.transport_id, "other", probe)
    sq_publish_config({"sliding_quarantine": {**config, "enabled": True}})
    assert enabled.wait(2)
    runtime.record_outcome(PAIR, Outcome.FAIL_429)
    assert probe.finished.wait(2)
    assert runtime.lifecycle.thread is worker
    assert_stopped(runtime)


def test_tick_and_probe_exceptions_do_not_kill_worker(
    runtime: SlidingQuarantineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-005: both ticker failures and physical probe failures are survivable."""
    probe = Probe(raises=True)
    runtime.register_transport(PAIR.transport_id, "other", probe)
    runtime.record_outcome(PAIR, Outcome.FAIL_429)
    original_tick = runtime.tick
    calls = 0

    def flaky_tick(now_s: float | None = None) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic tick failure")
        return original_tick(now_s)

    monkeypatch.setattr(runtime, "tick", flaky_tick)
    runtime.start()
    assert probe.finished.wait(2)
    worker = runtime.lifecycle.thread
    assert worker is not None and worker.is_alive()
    assert calls >= 3 and probe.calls == 2
    assert runtime.lifecycle.last_error == "RuntimeError"
    assert_stopped(runtime)


def test_stop_cancels_blocked_probe(runtime: SlidingQuarantineRuntime) -> None:
    """VER-005: cancellation wakes physical I/O and releases the only worker."""
    probe = Probe(blocked=True)
    runtime.register_transport(PAIR.transport_id, "other", probe)
    runtime.record_outcome(PAIR, Outcome.FAIL_429)
    runtime.start()
    assert probe.entered.wait(2)
    runtime.stop()
    assert probe.finished.wait(2), "blocked probe survived lifecycle cancellation"
    assert_stopped(runtime)


def test_drain_stops_ticker(runtime: SlidingQuarantineRuntime) -> None:
    """VER-005: facade drain ends the ticker between dispatches."""
    draining = Event()
    runtime.lifecycle.start(drain_event=draining)
    worker = runtime.lifecycle.thread
    assert worker is not None and worker.is_alive()
    draining.set()
    worker.join(2)
    assert not worker.is_alive()
    assert_stopped(runtime)
