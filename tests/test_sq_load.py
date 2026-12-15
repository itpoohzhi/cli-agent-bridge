"""W24: нагрузка, ограничение проб и память универсального карантина."""

from __future__ import annotations

import json
import math
import resource
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.sq_composition import SlidingQuarantineRuntime
from core.sq_probe_contract import ProbeTarget
from core.sq_runtime_lifecycle import RuntimeLifecycle
from core.sq_types import HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import (
    FakeClock,
    SqPaths,
    Stoppable,
    sq_clock as sq_clock,
    sq_isolation as sq_isolation,
    sq_runtimes as sq_runtimes,
)

class _FailedProbe:
    """Исполняет локальную неудачную пробу без сети и дочерних процессов."""

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Сохраняет карантин после единственной попытки."""
        return ProbeResult(target.pair, target.epoch, Outcome.FAIL_429, now_s)

def _wait_for_stop(lifecycle: RuntimeLifecycle) -> None:
    """Keep ticker dispatch under test control without wall-clock races."""
    lifecycle.stop_event.wait()

@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            sq_isolation: SqPaths, sq_runtimes: list[Stoppable]) -> SlidingQuarantineRuntime:
    """VER-010: isolate persistence and always join the controlled ticker."""
    monkeypatch.setattr(RuntimeLifecycle, "_run", _wait_for_stop)
    config = tmp_path / "load-config.json"
    config.write_text(json.dumps({"sliding_quarantine": {
        "enabled": True, "failure_threshold": 1, "probe_interval_s": 300.0,
        "max_pairs": 128, "max_concurrent_probes": 8, "max_probe_intents": 128,
    }}), encoding="utf-8")
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(config))
    result = SlidingQuarantineRuntime(
        cache_path=tmp_path / "quota.json", checkpoint_path=tmp_path / "checkpoint.json",
    )
    result.register_transport("load", "other", _FailedProbe())
    sq_runtimes.append(result)
    result.start()
    return result

def _quarantine(runtime: SlidingQuarantineRuntime, now: float) -> tuple[PairKey, ...]:
    """Заполняет все 128 мест реальными исходами пользовательских запросов."""
    pairs = tuple(PairKey(f"model-{index}", "load") for index in range(128))
    for pair in pairs:
        runtime.record_outcome(pair, Outcome.FAIL_429, now)
    assert runtime.owner.pair_count() == 128
    assert all(record.state is HealthState.QUARANTINED for record in runtime.owner.snapshots())
    return pairs

def _burst(runtime: SlidingQuarantineRuntime, count: int, now: float) -> list[float]:
    """Измеряет каждое решение в миллисекундах, обходя все пары по кругу."""
    samples: list[float] = []
    for index in range(count):
        model_id = f"model-{index % 128}"
        started = time.perf_counter_ns()
        decision = runtime.decide_route(model_id, "load", now)
        samples.append((time.perf_counter_ns() - started) / 1_000_000)
        assert not decision.allow
    return samples

def _assert_latency(samples: list[float]) -> None:
    """Проверяет QA-001 по ближайшему рангу p99 и абсолютному максимуму."""
    ordered = sorted(samples)
    p99 = ordered[math.ceil(len(ordered) * 0.99) - 1]
    assert p99 <= 5.0, f"p99={p99:.3f} мс"
    assert ordered[-1] <= 20.0, f"max={ordered[-1]:.3f} мс"

def test_295_rps_across_128_pairs(runtime: SlidingQuarantineRuntime, sq_clock: FakeClock) -> None:
    """QA-001: 2950 решений занимают не более 10 секунд при 128 парах."""
    now = sq_clock()
    _quarantine(runtime, now)
    started = time.perf_counter()
    samples = _burst(runtime, 2950, now)
    elapsed = time.perf_counter() - started
    assert len(samples) == 2950
    assert elapsed <= 10.0, f"Пропускная способность: {2950 / elapsed:.1f} запросов/с"
    _assert_latency(samples)

@pytest.mark.parametrize("state", (HealthState.QUARANTINED, HealthState.PROBING))
def test_overflow_preserves_128_protected_pairs(
    runtime: SlidingQuarantineRuntime, state: HealthState, sq_clock: FakeClock,
) -> None:
    """129-я пара не снимает запреты и сама получает явный отказ в допуске."""
    now = sq_clock()
    pairs = _quarantine(runtime, now)
    if state is HealthState.PROBING:
        for pair in pairs:
            runtime.owner.acquire_probe(pair, now, runtime.epoch_owner.epoch)
    before = runtime.owner.snapshots()
    overflow = PairKey("model-128", "load")
    runtime.record_outcome(overflow, Outcome.FAIL_429, now)
    decision = runtime.decide_route(overflow.model_id, overflow.transport_id, now)
    assert (decision.allow, decision.reason) == (False, "capacity_exhausted")
    assert runtime.owner.snapshot(overflow) is None
    assert runtime.owner.pair_count() == 128
    assert runtime.owner.snapshots() == before
    assert all(not runtime.decide_route(pair.model_id, pair.transport_id, now).allow
               for pair in pairs)

def test_probe_queue_and_user_path_are_bounded(runtime: SlidingQuarantineRuntime, sq_clock: FakeClock) -> None:
    """QA-002: восемь физических аренд и полная очередь не блокируют трафик."""
    now = sq_clock()
    pairs = _quarantine(runtime, now)
    scheduler, epoch = runtime.scheduler, runtime.epoch_owner.epoch
    for pair in pairs:
        assert scheduler.enqueue(pair, epoch, now)
    assert scheduler.stats() == (0, 128)
    assert not scheduler.enqueue(PairKey("overflow", "load"), epoch, now)
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(scheduler.acquire_next, now) for _ in range(16)]
        leases = [lease for future in futures if (lease := future.result(timeout=1)) is not None]
        assert len(leases) == 8
        assert scheduler.stats() == (8, 120)
        for index in range(8):
            assert scheduler.enqueue(PairKey(f"waiting-{index}", "load"), epoch, now)
        assert scheduler.stats() == (8, 128)
        assert not scheduler.enqueue(PairKey("overflow", "load"), epoch, now)
        assert scheduler.acquire_next(now) is None
        samples = pool.submit(_burst, runtime, 1024, now).result(timeout=1.0)
        _assert_latency(samples)
        assert scheduler.stats() == (8, 128)
    for lease in leases:
        assert scheduler.release(lease.lease_id)
    assert scheduler.acquire_next(now) is not None
    assert scheduler.stats() == (1, 127)

def _rss_bytes() -> int:
    """Приводит максимальный RSS macOS в байтах и Linux в КиБ к байтам."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak) * (1 if sys.platform == "darwin" else 1024)

def _run_ticks(
    runtime: SlidingQuarantineRuntime, indices: range, tick_at: float,
) -> int:
    """Выполняет решения и тики на заданном времени, проверяя границы планировщика."""
    probes = 0
    for index in indices:
        decision = runtime.decide_route(f"model-{index % 128}", "load", tick_at)
        probes += runtime.tick(tick_at)
        active, queued = runtime.scheduler.stats()
        assert (decision.allow, active <= 8, queued <= 128) == (False, True, True)
    return probes

def test_rss_growth_under_10000_decisions_and_ticks(
    runtime: SlidingQuarantineRuntime, sq_clock: FakeClock,
) -> None:
    """Десять тысяч решений и тиков удерживают прирост пикового RSS ниже 32 МиБ."""
    now = sq_clock()
    _quarantine(runtime, now)
    before = _rss_bytes()
    probes = _run_ticks(runtime, range(128), now)
    assert probes == 0
    probes += _run_ticks(runtime, range(128, 10_000), now + 300.0)
    growth = _rss_bytes() - before
    assert growth < 32 * 1024 * 1024, f"Прирост RSS: {growth / 1024**2:.2f} МиБ"
    assert (
        probes,
        runtime.owner.pair_count(),
        runtime.scheduler.stats(),
        all(record.state is HealthState.QUARANTINED for record in runtime.owner.snapshots()),
    ) == (128, 128, (0, 0), True)

def test_bounded_history_under_traffic_updates(runtime: SlidingQuarantineRuntime, sq_clock: FakeClock) -> None:
    """VER-003: actual observations saturate bounded history within load budgets."""
    now = sq_clock()
    before = _rss_bytes()
    samples: list[float] = []
    started = time.perf_counter()
    for index in range(10_000):
        pair = PairKey(f"model-{index % 8}", "load")
        observed = time.perf_counter_ns()
        runtime.record_outcome(pair, Outcome.SUCCESS, now)
        samples.append((time.perf_counter_ns() - observed) / 1_000_000)
    assert time.perf_counter() - started <= 10.0
    _assert_latency(samples)
    records = runtime.owner.snapshots()
    assert len(records) == 8
    assert all(len(record.samples) == 512 for record in records)
    assert all(record.window_incomplete_until_s == now + 300.0 for record in records)
    assert all(record.state is HealthState.LIVE for record in records)
    assert _rss_bytes() - before < 32 * 1024 * 1024
