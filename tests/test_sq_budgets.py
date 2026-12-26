# pyright: strict
"""CLM-02..05: SQ durability, bounded persistence, and warm admission budgets."""
from __future__ import annotations

import builtins
import fcntl
import io
import json
import math
import os
import select
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, current_thread
from types import SimpleNamespace
from typing import ParamSpec, TypeVar

import pytest

from core import sq_config_adapter, sq_file_lock
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_cache_lock import CacheLockError, LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_mirror_fsm import Records, stamp_record
from core.sq_storage_worker import BundleWriter, StorageWorker
from core.sq_types import ConfigSnapshot, HealthState, PairKey
from tests.sq_test_support import FakeClock, SqPaths, sq_isolation as sq_isolation

NOW = 1_800_000_000.0
BAN_UNTIL = NOW + 1200
LIMIT = 128
POLICY = ConfigSnapshot(max_pairs=LIMIT)
PAIRS = tuple(PairKey(f"model-{i:03d}", "route") for i in range(LIMIT))
OLDEST = "BRIDGE_SQ_OLDEST_UNACKED_FAIL_CLOSED_S"
_P = ParamSpec("_P")
_T = TypeVar("_T")


def _p95(samples: Sequence[float]) -> float:
    return sorted(samples)[math.ceil(0.95 * len(samples)) - 1]


def _live_entries(epoch: int) -> tuple[CheckpointEntry, ...]:
    return tuple(CheckpointEntry(pair, HealthState.QUARANTINED, 1, BAN_UNTIL, 0.0, epoch, 1,
                                 quarantine_started_at_s=NOW)
                 for pair in PAIRS)


def _assert_bounded(store: HealthBundleStore) -> BundleState:
    assert store.path.stat().st_size <= 264 * 1024
    state = store.load(NOW)
    assert state is not None
    assert len(state.mirror_entries) + len(state.mirror_tombstones) <= LIMIT
    return state


def _rotate_history(writer: BundleWriter) -> list[float]:
    flushes: list[float] = []
    for first in range(1, 1001, LIMIT):
        epochs = range(first, min(first + LIMIT, 1001))
        changes = tuple(
            CacheProjectionDelta(f"retired-{epoch}@route", action, expires, f"boot-{epoch}", epoch, version)
            for epoch in epochs
            for action, expires, version in (("set", NOW + 3600, 1), ("clear", 0.0, 2))
        )
        writer.submit(CheckpointEnvelope(f"boot-{epochs[-1]}", epochs[-1], NOW, ()), changes, NOW, LIMIT)
        started = time.perf_counter()
        assert writer.worker.flush_once(NOW)
        flushes.append(time.perf_counter() - started)
        assert _assert_bounded(writer.store).epoch == epochs[-1]
    return flushes


@pytest.mark.parametrize("colour", ["blue", "green"])
def test_storage_bundle_size_under_epoch_churn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths, colour: str,
) -> None:
    store = HealthBundleStore(tmp_path / "hub" / colour / "admission" / "health.v2.json", config=POLICY)
    writer = BundleWriter(store)
    fsync = os.fsync
    calls: list[bool] = []

    def count_fsync(fd: int) -> None:
        calls.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        fsync(fd)

    monkeypatch.setattr(writer.worker, "start", lambda: None)
    monkeypatch.setattr(os, "fsync", count_fsync)
    elapsed = _rotate_history(writer)
    epoch, boot = 1001, "live-boot"
    checkpoint = CheckpointEnvelope(boot, epoch, NOW, _live_entries(epoch))
    live = tuple(CacheProjectionDelta(f"{p.model_id}@{p.transport_id}", "set", BAN_UNTIL, boot, epoch, 1)
                 for p in PAIRS)
    writer.submit(checkpoint, live, NOW, LIMIT)
    started = time.perf_counter()
    assert writer.worker.flush_once(NOW)
    elapsed.append(time.perf_counter() - started)
    assert calls == [False, True] * len(elapsed)
    assert _p95(elapsed) <= 0.45
    state = _assert_bounded(store)
    assert state.checkpoint == checkpoint and {delta.cache_key for delta in live} == state.mirror_entries.keys()
    assert state.mirror_tombstones == {} and state.fence_epoch == 1000
    stale = CacheProjectionDelta("retired-1@route", "set", NOW + 3600, "boot-1", 1, 100)
    writer.submit(checkpoint, (stale,), NOW, LIMIT)
    assert writer.worker.flush_once(NOW)
    assert _assert_bounded(store).mirror_entries == state.mirror_entries
    overflow = CacheProjectionDelta("overflow@route", "set", NOW + 3600, boot, epoch, 1)
    with pytest.raises(CacheLockError, match="max_keys"):
        writer.submit(checkpoint, (overflow,), NOW, LIMIT)
    assert _assert_bounded(store).mirror_entries == state.mirror_entries


@pytest.mark.parametrize("override", [None, "1.25"], ids=["default-3s", "configured"])
def test_storage_dirty_age_survives_old_ack(
    monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths, override: str | None,
) -> None:
    budget = 3.0 if override is None else float(override)
    if override is not None:
        monkeypatch.setenv(OLDEST, override)
    first, latest, release_first, release_latest = Event(), Event(), Event(), Event()
    writes: list[int] = []

    def save(seq: int) -> bool:
        writes.append(seq)
        (first if seq == 1 else latest).set()
        return (release_first if seq == 1 else release_latest).wait(5)

    worker = StorageWorker(save, clock=lambda: NOW)
    worker.start()
    try:
        worker.submit(1, 1, now_s=NOW)
        assert first.wait(5)
        worker.submit(2, 2, now_s=NOW + 0.25)
        worker.submit(3, 3, now_s=NOW + 0.5)
        assert not worker.flush_once(NOW + 0.75) and writes == [1]
        assert worker.oldest_unacked_at_s == NOW and worker.acked_seq == -1
        release_first.set()
        assert latest.wait(5) and writes == [1, 3]
        assert worker.acked_seq == 1 and worker.oldest_unacked_at_s == NOW
        assert not worker.is_fail_closed(NOW + budget - 0.001)
        assert worker.is_fail_closed(NOW + budget)
        assert not worker.flush_once(NOW + budget)
    finally:
        release_first.set()
        release_latest.set()
        assert worker.stop(5)
    assert writes == [1, 3] and worker.acked_seq == 3
    assert worker.oldest_unacked_at_s is None and not worker.is_fail_closed(NOW + budget)


_LOCK_HOLDER = """
import fcntl, sys
with open(sys.argv[1], "ab") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked", flush=True)
    sys.stdin.read(1)
"""


@contextmanager
def _hold_foreign_lock(lock_path: Path) -> Generator[None]:
    with subprocess.Popen([sys.executable, "-I", "-B", "-c", _LOCK_HOLDER, str(lock_path)],
                          cwd=lock_path.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout is not None
            ready, _, _ = select.select([child.stdout], [], [], 5)
            assert ready and child.stdout.readline().strip() == "locked"
            yield
        finally:
            try:
                _, errors = child.communicate(input="\n", timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                _ = child.communicate()
                raise
            assert child.returncode == 0, errors


@pytest.mark.parametrize("bundle", [True, False], ids=["health", "mirror"])
@pytest.mark.parametrize("virtual", [True, False], ids=["deadline", "wall-time"])
def test_storage_lock_is_bounded_against_foreign_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bundle: bool, virtual: bool,
) -> None:
    store = HealthBundleStore(tmp_path / "health.v2.json", file_lock_timeout_s=10 if virtual else 0.1)
    mirror = LockedCacheMirror(tmp_path / "cooldowns.v2.json", file_lock_timeout_s=0.5 if virtual else 0.1)
    lock_path = store.lock_path if bundle else mirror.lock_path
    read: Callable[[float], object] = store.load if bundle else mirror.read_active
    clock = FakeClock(0.0)
    error = TimeoutError if bundle else CacheLockError
    with _hold_foreign_lock(lock_path), monkeypatch.context() as patch:
        if virtual:
            patch.setattr(sq_file_lock, "time", SimpleNamespace(monotonic=clock, sleep=clock.advance))
        started = time.monotonic()
        with pytest.raises(error, match="acquisition timed out"):
            _ = read(NOW)
        assert time.monotonic() - started <= 0.5
        if virtual:
            assert 0 < clock() <= 0.5
    assert read(NOW) == (None if bundle else {})


@pytest.fixture
def warm_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sq_isolation: SqPaths,
) -> Iterator[SlidingQuarantineRuntime]:
    config = sq_isolation.dynamic_config
    config.write_text(json.dumps({"sliding_quarantine": {"enabled": True, "max_pairs": LIMIT}}))
    # Keep the actual config adapter inside a warmed TTL window throughout the burst.
    monkeypatch.setattr(sq_config_adapter, "time", SimpleNamespace(monotonic=lambda: 0.0))
    health = tmp_path / "health.v2.json"
    epoch, boot = 1, "warm-boot"
    checkpoint = CheckpointEnvelope(boot, epoch, NOW, _live_entries(epoch))
    mirror: Records = {f"{p.model_id}@{p.transport_id}": {
        **stamp_record((boot, epoch, 1)), "expires_at": BAN_UNTIL, "reason": "sliding_quarantine",
    } for p in PAIRS}
    cache = tmp_path / "cooldowns.v2.json"
    cache.write_text(json.dumps({f"limited-{i}@route": {"expires_at": NOW + 7200, "reason": "quota"}
                                 for i in range(LIMIT)}))
    _ = HealthBundleStore(health, config=POLICY).save_atomic(
        BundleState("local", "local", epoch, boot, 0, checkpoint, mirror, {}, 0),
    )
    runtime = SlidingQuarantineRuntime(cache_path=cache, checkpoint_path=health)
    try:
        assert not runtime.decide_route(PAIRS[0].model_id, PAIRS[0].transport_id, NOW).allow
        assert runtime.owner.pair_count() == LIMIT
        yield runtime
    finally:
        runtime.stop(NOW)


def _deny_hot_io(original: Callable[_P, _T]) -> Callable[_P, _T]:
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        if current_thread().name.startswith("sq-hot"):
            raise AssertionError(f"decide_route performed file I/O via {original.__name__}")
        return original(*args, **kwargs)

    return guarded


def test_hot_path_decide_route_has_no_file_io(
    warm_runtime: SlidingQuarantineRuntime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    concurrent = 16
    start = Barrier(concurrent)

    def burst() -> tuple[list[float], list[float]]:
        admission: list[float] = []
        sweep: list[float] = []
        _ = start.wait(5)
        for _ in range(3):
            batch = time.perf_counter()
            for pair in PAIRS[:53]:
                began = time.perf_counter()
                decision = warm_runtime.decide_route(pair.model_id, pair.transport_id, NOW)
                admission.append(time.perf_counter() - began)
                assert not decision.allow and decision.state is HealthState.QUARANTINED
            sweep.append(time.perf_counter() - batch)
        return admission, sweep

    with monkeypatch.context() as guard, ThreadPoolExecutor(concurrent, thread_name_prefix="sq-hot") as pool:
        for module, names in ((os, ("open", "stat", "lstat", "fstat", "read", "write", "fsync", "replace")),
                              (io, ("open",)), (builtins, ("open",)), (fcntl, ("flock",))):
            for name in names:
                guard.setattr(module, name, _deny_hot_io(getattr(module, name)))
        tasks = [pool.submit(burst) for _ in range(concurrent)]
        results = [task.result(timeout=10) for task in tasks]
    p95_route = _p95([sample for admission, _ in results for sample in admission])
    p95_sweep = _p95([sample for _, sweeps in results for sample in sweeps])
    assert p95_route <= 0.002, f"p95 decide_route={p95_route * 1000:.3f} ms"
    assert p95_sweep <= 0.025, f"p95 53-model sweep={p95_sweep * 1000:.3f} ms"
