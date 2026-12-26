"""W07 load/NFR: warm decide_route latency, memory, retry budget and recovery latency."""
# pyright: reportPrivateUsage=false
from __future__ import annotations

import gc
import importlib
import inspect
import math
import resource
import sys
import threading
import time
import tracemalloc
from collections.abc import Callable
from functools import partial
from pathlib import Path
from threading import Event
from typing import Protocol, cast

import pytest

from core.sq_bundle_lifecycle import rebind_bundle
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_checkpoint import CheckpointEnvelope, records_to_entries
from core.sq_epoch import EpochOwner
from core.sq_mirror_fsm import MirrorSnapshot
from core.sq_runtime_effects import RuntimeEffects
from core.sq_storage import BUNDLE_SUFFIX
from core.sq_storage_recovery import (
    RECOVERY_BASE_INTERVAL_ENV,
    RECOVERY_DEFAULT_CHUNK_BYTES,
    RECOVERY_DEFAULT_MAX_BACKOFF_S,
    RECOVERY_FLAG_ENV,
    RecoveryConfig,
)
from core.sq_storage_worker import BundleWriter, StorageWorker
from core.sq_types import Outcome, PairKey

_WAIT_S = 10.0
_DECISIONS, _PAIRS, _MAX_KEYS = 590, 8, 64  # two seconds of the 295 rps profile
_P95_MS, _P99_MS, _MAX_MS = 2.0, 5.0, 20.0
_MEMORY_LIMIT = 32 * 1024 * 1024
_WORKER_ENV = "BRIDGE_SQ_WORKER_INTERVAL_S"
_IO_EVENTS = frozenset({"open", "os.rename", "os.mkdir", "fcntl.flock"})
_AUDIT = threading.local()


def _audit(event: str, _args: tuple[object, ...]) -> None:
    sink = cast("list[str] | None", getattr(_AUDIT, "sink", None))
    if sink is not None and event in _IO_EVENTS:
        sink.append(event)


sys.addaudithook(_audit)  # permanent per process; inert unless this thread sets a sink


# --- ADAPTER: core.sq_composition ---
class _Runtime(Protocol):
    effects: RuntimeEffects

    def start(self) -> None: ...
    def stop(self, now_s: float) -> None: ...
    def record_outcome(self, pair: PairKey, outcome: Outcome) -> object: ...
    def decide_route(self, model_id: str, transport_id: str) -> object: ...


def _new_runtime(root: Path) -> _Runtime:
    module = importlib.import_module("core.sq_composition")
    factory = cast("Callable[..., _Runtime]", getattr(module, "SlidingQuarantineRuntime"))
    return factory(cache_path=root / "cooldown.json", checkpoint_path=root / f"health{BUNDLE_SUFFIX}")


def _pair(n: int) -> PairKey:
    return PairKey(model_id=f"model-{n}", transport_id="cli-test")


def _record(runtime: _Runtime, n: int) -> None:
    _ = runtime.record_outcome(_pair(n), Outcome.FAIL_429)


def _route(runtime: _Runtime, n: int) -> None:
    _ = runtime.decide_route(f"model-{n}", "cli-test")
# --- END ADAPTER ---


def _wrap(patch: pytest.MonkeyPatch, name: str, hook: Callable[[Callable[[], object]], object]) -> None:
    static = isinstance(inspect.getattr_static(HealthBundleStore, name), staticmethod)
    original = cast("Callable[..., object]", getattr(HealthBundleStore, name))

    def patched(self: object, *args: object, **kwargs: object) -> object:
        bound = original if static else partial(original, self)
        return hook(partial(bound, *args, **kwargs))

    patch.setattr(HealthBundleStore, name, patched)


class _Fault:
    """Dir-fsync fault and barrier, plus read-back timing."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.failures, self.hold, self.failed_at = 0, False, 0.0
        self.held, self.release, self.verified = Event(), Event(), Event()
        self.readback_s: list[float] = []
        _wrap(patch, "_fsync_dir", self.fsync)
        _wrap(patch, "verify_unknown", self.verify)

    def fsync(self, call: Callable[[], object]) -> object:
        if self.failures > 0:
            self.failures -= 1
            self.failed_at = time.perf_counter()
            raise OSError("injected_dir_fsync")
        if self.hold:
            self.hold = False
            self.held.set()
            _ = self.release.wait(_WAIT_S)
        return call()

    def verify(self, call: Callable[[], object]) -> object:
        started = time.perf_counter()
        try:
            return call()
        finally:
            self.readback_s.append(time.perf_counter() - started)
            self.verified.set()


def _percentile(ordered: list[float], quantile: float) -> float:
    return ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]


def _envelope() -> CheckpointEnvelope:
    stamp = EpochOwner(initial_epoch=1).current()
    return CheckpointEnvelope(stamp.boot_id, stamp.epoch, time.time(), records_to_entries(()))


def _state(envelope: CheckpointEnvelope, seq: int) -> BundleState:
    mirror = MirrorSnapshot({}, {}, {})
    return BundleState("local", "local", envelope.epoch, envelope.boot_id, seq, envelope,
                       mirror.owned, mirror.tombstones, 0)


def _direct_worker(path: Path, clock: Callable[[], float]) -> StorageWorker[BundleState]:
    store = HealthBundleStore(path)
    config = RecoveryConfig(True, RECOVERY_DEFAULT_CHUNK_BYTES, 1.0, RECOVERY_DEFAULT_MAX_BACKOFF_S)
    return StorageWorker(
        store.save_atomic, clock=clock, recovery_config=config,
        verify_fn=lambda ticket, confirm, chunk: store.verify_unknown(ticket, confirm, chunk_bytes=chunk),
    )


def _measure(runtime: _Runtime) -> tuple[list[float], list[str]]:
    samples: list[float] = []
    io_events: list[str] = []
    _AUDIT.sink = io_events
    try:
        for index in range(_DECISIONS):
            started = time.perf_counter_ns()
            _route(runtime, index % _PAIRS)
            samples.append((time.perf_counter_ns() - started) / 1e6)
    finally:
        _AUDIT.sink = None
    return sorted(samples), io_events


def test_warm_decide_route_under_held_flock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name, value in (("BRIDGE_SQ_ENABLED", "1"), (_WORKER_ENV, "0.05"),
                        (RECOVERY_FLAG_ENV, "true"), (RECOVERY_BASE_INTERVAL_ENV, "0.05")):
        monkeypatch.setenv(name, value)
    fault = _Fault(monkeypatch)
    runtime = _new_runtime(tmp_path)
    store = HealthBundleStore(tmp_path / f"health{BUNDLE_SUFFIX}")
    runtime.effects._bundle = rebind_bundle(runtime.effects._bundle, store)
    try:
        runtime.start()
        for n in range(_PAIRS):
            _record(runtime, n)
            _route(runtime, n)
        writer = runtime.effects._bundle
        assert writer is not None
        fault.hold, fault.failures = True, 1
        _record(runtime, _PAIRS)
        assert fault.held.wait(_WAIT_S)  # read-back is parked while it owns the bundle flock
        assert writer.worker.commit_unknown
        samples, io_events = _measure(runtime)
        assert writer.worker.commit_unknown
    finally:
        fault.release.set()
        runtime.stop(now_s=time.time())
    p95, p99, worst = _percentile(samples, 0.95), _percentile(samples, 0.99), samples[-1]
    print(f"decide_route n={len(samples)} p95={p95:.3f}ms p99={p99:.3f}ms max={worst:.3f}ms")
    assert io_events == []
    assert p95 <= _P95_MS and p99 <= _P99_MS and worst <= _MAX_MS


def _fault_cycle(worker: StorageWorker[BundleState], fault: _Fault, envelope: CheckpointEnvelope,
                 seq: int, now: list[float]) -> None:
    fault.failures = 1
    worker.submit(seq, _state(envelope, seq), now_s=now[0])
    assert not worker.flush_once(now[0])
    assert worker.commit_unknown
    now[0] += 2.0
    _ = worker.reconcile_once(now[0])
    assert not worker.commit_unknown and worker.acked_seq == seq


def test_memory_stays_bounded_across_fault_cycles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fault, envelope, now = _Fault(monkeypatch), _envelope(), [0.0]
    worker = _direct_worker(tmp_path / f"health{BUNDLE_SUFFIX}", lambda: now[0])
    for seq in range(1, 5):
        _fault_cycle(worker, fault, envelope, seq, now)
    _ = gc.collect()
    scale = 1 if sys.platform == "darwin" else 1024
    peak_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        for seq in range(5, 105):
            _fault_cycle(worker, fault, envelope, seq, now)
        _ = gc.collect()
        traced = tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()
    rss = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - peak_before) * scale
    print(f"fault cycles=100 traced_delta={traced}B peak_rss_delta={rss}B")
    assert traced < _MEMORY_LIMIT and rss < _MEMORY_LIMIT


def test_persistent_fault_retry_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fault, now = _Fault(monkeypatch), [0.0]
    worker = _direct_worker(tmp_path / f"health{BUNDLE_SUFFIX}", lambda: now[0])
    fault.failures = sys.maxsize
    worker.submit(1, _state(_envelope(), 1), now_s=0.0)
    assert not worker.flush_once(0.0)
    assert worker.commit_unknown
    first_minute = 0
    for step in range(1, 1201):  # fake clock: 0.5 s steps up to 600 s
        now[0] = step * 0.5
        _ = worker.reconcile_once(now[0])
        if step == 120:
            first_minute = worker.recovery_metrics.attempts
    total = worker.recovery_metrics.attempts
    print(f"retry attempts 60s={first_minute} 600s={total}")
    assert 4 <= first_minute <= 5 and 12 <= total <= 14
    assert worker.commit_unknown


@pytest.mark.parametrize(("interval", "rounds"), [(None, 3), ("0.05", 20)])
def test_live_unknown_to_ack_latency(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                     interval: str | None, rounds: int) -> None:
    monkeypatch.setenv(RECOVERY_FLAG_ENV, "true")
    for name in (_WORKER_ENV, RECOVERY_BASE_INTERVAL_ENV):
        if interval is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, interval)
    fault, envelope = _Fault(monkeypatch), _envelope()
    writer = BundleWriter(HealthBundleStore(tmp_path / f"health{BUNDLE_SUFFIX}"))
    latencies: list[float] = []
    try:
        for seq in range(1, rounds + 1):
            fault.verified.clear()
            fault.failures = 1
            writer.submit(envelope, (), time.time(), _MAX_KEYS)
            assert fault.verified.wait(_WAIT_S)
            latencies.append(time.perf_counter() - fault.failed_at)
            assert not writer.worker.commit_unknown and writer.worker.acked_seq >= seq
    finally:
        assert writer.worker.stop(_WAIT_S)
    readback_p95 = _percentile(sorted(fault.readback_s), 0.95)
    print(f"interval={interval or 'default'} unknown->ACK max={max(latencies):.3f}s "
          f"readback->ACK p95={readback_p95 * 1000:.1f}ms")
    assert max(latencies) <= 2.0 and readback_p95 <= 0.95


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))
