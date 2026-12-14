from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import HealthCheckpointStore
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_probe_contract import BackendKind, ProbeTarget
from core.sq_transition import PairHealthRecord
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import (
    FakeClock,
    SqPaths,
    Stoppable,
    sq_clock as sq_clock,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

PAIR = PairKey("recovery-model", "actual-route")
CACHE_KEY = "recovery-model@actual-route"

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
                "quarantine_ttl_s": 30.0,
                "probe_interval_s": 0.0,
                "tick_interval_s": 1000.0,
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

def record(runtime: SlidingQuarantineRuntime) -> PairHealthRecord:
    result = runtime.owner.snapshot(PAIR)
    assert result is not None
    return result

def quarantine(runtime: SlidingQuarantineRuntime, clock: FakeClock) -> float:
    runtime.record_outcome(PAIR, Outcome.FAIL_429, clock())
    result = record(runtime)
    assert result.state is HealthState.QUARANTINED
    assert result.quarantine_until_s == clock() + 30
    return result.quarantine_until_s

def assert_durable_live(paths: SqPaths, now: float) -> None:
    """VER-008: independently reopen both durable stores, including tombstones."""
    saved = HealthCheckpointStore(paths.checkpoint).load(now)
    assert saved is not None
    entry = next(r for r in saved.records if r.pair == PAIR)
    assert entry.state is HealthState.LIVE
    raw: dict[str, Any] = json.loads(paths.quota_cache.read_text())
    assert CACHE_KEY not in raw
    assert CACHE_KEY in raw["_tombstones"]
    assert CACHE_KEY not in LockedCacheMirror(paths.quota_cache).read_active(now)

@pytest.mark.parametrize("offset", [-0.001, 0.0, 0.001])
def test_no_probe_expiry_boundary(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    sq_isolation: SqPaths,
    offset: float,
) -> None:
    """OPEN-01: expiry without a successful response keeps the pair quarantined."""
    until = quarantine(runtime, sq_clock)
    now = until + offset
    decision = runtime.decide_route(PAIR.model_id, PAIR.transport_id, now)
    assert decision.allow is False
    current = record(runtime)
    assert current.last_probe_at_s == 0
    assert current.state is HealthState.QUARANTINED
    if offset >= 0:
        assert current.last_detail == "quarantine_expired"
        assert CACHE_KEY in LockedCacheMirror(sq_isolation.quota_cache).read_active(now)

@pytest.mark.parametrize("offset", [0.0, 0.001])
def test_post_expiry_traffic_success(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    sq_isolation: SqPaths,
    offset: float,
) -> None:
    """VER-007: first successful traffic at/after TTL durably recovers."""
    until = quarantine(runtime, sq_clock)
    runtime.record_outcome(PAIR, Outcome.SUCCESS, until + offset)
    current = record(runtime)
    assert current.state is HealthState.LIVE
    assert current.consecutive_failures == 0
    assert all(s.outcome is Outcome.SUCCESS for s in current.samples)
    assert_durable_live(sq_isolation, until + offset)

class HeldProbe:
    def __init__(self) -> None:
        self.entered, self.release = Event(), Event()
        self.target: ProbeTarget | None = None

    def ready(self, target: ProbeTarget) -> bool:
        return True

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        self.target = target
        self.entered.set()
        assert self.release.wait(2), "test did not release physical probe"
        return ProbeResult(target.pair, target.epoch, Outcome.FAIL_503, now_s)

def _assert_probing_blocked(runtime: SlidingQuarantineRuntime, until: float) -> None:
    before = record(runtime).state
    allowed = runtime.decide_route(PAIR.model_id, PAIR.transport_id, until).allow
    after = record(runtime).state
    assert (before, allowed, after) == (HealthState.PROBING, False, HealthState.PROBING)

def _advance_and_maybe_recover(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    until: float,
    traffic_offset: float | None,
) -> None:
    gen_before = record(runtime).recovery_generation
    if traffic_offset is None:
        sq_clock.advance(1.0)
        _assert_probing_blocked(runtime, until)
        return
    sq_clock.advance(1.0 + traffic_offset)
    _assert_probing_blocked(runtime, until)
    runtime.record_outcome(PAIR, Outcome.SUCCESS, until + traffic_offset)
    live = record(runtime)
    assert (live.state, live.recovery_generation) == (HealthState.LIVE, gen_before + 1)

def _run_held_probe(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    until: float,
    traffic_offset: float | None,
) -> None:
    probe = HeldProbe()
    runtime.register_transport(PAIR.transport_id, "other", probe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runtime.tick)
        try:
            assert probe.entered.wait(1)
            _advance_and_maybe_recover(runtime, sq_clock, until, traffic_offset)
        finally:
            probe.release.set()
        future.result(timeout=1)

def _assert_probe_outcome(
    final: PairHealthRecord,
    until: float,
    gen_before: int,
    traffic_offset: float | None,
) -> None:
    if traffic_offset is not None:
        assert (final.state, final.recovery_generation) == (
            HealthState.LIVE,
            gen_before + 1,
        )
        return
    assert final.state is HealthState.QUARANTINED
    assert final.quarantine_until_s == until
    assert final.last_outcome is Outcome.FAIL_503

@pytest.mark.parametrize("traffic_offset", [None, 0.0, 0.001])
def test_probe_at_expiry_and_traffic_recovery(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    traffic_offset: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1-в: traffic success during PROBING recovers now and fences stale probe."""
    until = quarantine(runtime, sq_clock)
    gen_before = record(runtime).recovery_generation
    monkeypatch.setattr("core.sq_composition.time", SimpleNamespace(time=sq_clock))
    sq_clock.advance(until - 1 - sq_clock())
    _run_held_probe(runtime, sq_clock, until, traffic_offset)
    assert not runtime.scheduler.active_leases()
    _assert_probe_outcome(record(runtime), until, gen_before, traffic_offset)

def test_stale_generation_after_recovery_and_requarantine(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
) -> None:
    """VER-007: an old result cannot alter a new quarantine in the same epoch."""
    until = quarantine(runtime, sq_clock)
    old = record(runtime)
    acquired, _ = runtime.owner.acquire_probe(
        PAIR, until - 1, old.epoch, old.recovery_generation
    )
    assert acquired.state is HealthState.PROBING
    recovered, _ = runtime.owner.apply_probe_result(
        ProbeResult(PAIR, old.epoch, Outcome.SUCCESS, until), old.recovery_generation
    )
    assert recovered.state is HealthState.LIVE
    runtime.record_outcome(PAIR, Outcome.FAIL_429, until + 1)
    current = record(runtime)
    assert current.state is HealthState.QUARANTINED and current.epoch == old.epoch
    assert current.recovery_generation > old.recovery_generation
    stale = ProbeResult(PAIR, old.epoch, Outcome.SUCCESS, until + 2)
    updated, effects = runtime.owner.apply_probe_result(stale, old.recovery_generation)
    assert updated == current and effects == ()
    assert record(runtime) == current

def test_restart_repairs_failed_cache_publication(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    sq_isolation: SqPaths,
    sq_runtimes: list[Stoppable],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-008: crash after checkpoint success cannot resurrect stale cache state."""
    quarantine(runtime, sq_clock)
    before = json.loads(sq_isolation.quota_cache.read_text())
    assert CACHE_KEY in before

    def fail_publication(*args: object, **kwargs: object) -> None:
        raise OSError("injected cache publication failure")

    original = runtime.mirror.apply_deltas
    monkeypatch.setattr(runtime.mirror, "apply_deltas", fail_publication)
    with pytest.raises(OSError, match="injected cache publication failure"):
        runtime.unban(PAIR, sq_clock.advance(1))
    saved = HealthCheckpointStore(sq_isolation.checkpoint).load(sq_clock())
    assert saved is not None and saved.records[0].state is HealthState.LIVE
    assert json.loads(sq_isolation.quota_cache.read_text()) == before
    assert runtime.effects.last_error == "cache_publication_failed"
    restarted = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    sq_runtimes.append(restarted)
    # Lazy restore performs the same reconciliation as startup, with no background race.
    assert restarted.decide_route(PAIR.model_id, PAIR.transport_id, sq_clock()).allow
    assert_durable_live(sq_isolation, sq_clock())
    monkeypatch.setattr(runtime.mirror, "apply_deltas", original)

class _CountingProbe:
    calls: int = 0

    def ready(self, target: ProbeTarget) -> bool:
        return True

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        self.calls += 1
        return ProbeResult(target.pair, target.epoch, Outcome.FAIL_503, now_s)

def test_foreground_probe_blocks_deferred_background_lease(
    runtime: SlidingQuarantineRuntime,
    sq_clock: FakeClock,
    sq_publish_config: Callable[[object], Path],
) -> None:
    """RW-004: foreground probe in the same window blocks a deferred leased probe."""
    sq_publish_config({"sliding_quarantine": {
        "enabled": True, "failure_threshold": 1,
        "quarantine_ttl_s": 300.0, "probe_interval_s": 300.0, "tick_interval_s": 1000.0,
    }})
    dispatcher = _CountingProbe()
    runtime.register_transport(PAIR.transport_id, "other", dispatcher)
    runtime.record_outcome(PAIR, Outcome.FAIL_429, sq_clock())
    rec = record(runtime)
    lease_ts = sq_clock.advance(rec.quarantine_until_s - sq_clock())
    for pair in runtime.owner.due_probes(lease_ts, runtime.epoch_owner.epoch):
        runtime.scheduler.enqueue(pair, rec.epoch, lease_ts, rec.recovery_generation)
    lease = runtime.scheduler.acquire_next(lease_ts)
    assert lease is not None
    target = ProbeTarget(
        pair=PAIR, backend_kind=BackendKind.OTHER.value, enabled=True, epoch=rec.epoch
    )
    runtime.owner.mark_probe_attempt(PAIR, lease_ts)
    runtime.single_route_gate.observe_probe(PAIR, lease_ts)
    dispatched = runtime._dispatch(runtime.scheduler, lease, target, lease_ts + 1)
    current = record(runtime)
    assert (
        dispatched, dispatcher.calls, current.state, current.last_probe_at_s,
        runtime.tick(lease_ts + 299), runtime.tick(lease_ts + 300),
    ) == (0, 0, HealthState.QUARANTINED, lease_ts, 0, 1)
