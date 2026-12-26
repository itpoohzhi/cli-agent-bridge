"""W07 E2E: runtime -> real StorageWorker thread -> automatic COMMIT_UNKNOWN recovery."""
# pyright: reportPrivateUsage=false
from __future__ import annotations

import importlib
import inspect
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Condition, Event, RLock
from typing import Protocol, cast

import pytest

from core.sq_bundle_lifecycle import rebind_bundle
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_runtime_effects import RuntimeEffects
from core.sq_storage import BUNDLE_SUFFIX
from core.sq_storage_queue import StorageQueue
from core.sq_storage_recovery import RECOVERY_BASE_INTERVAL_ENV, RECOVERY_FLAG_ENV
from core.sq_storage_worker import BundleWriter
from core.sq_types import ConfigSnapshot, Outcome, PairKey

_WAIT_S = 10.0
_SHORT_JOIN_S = 0.2
_IDLE_CYCLES = 4
_THREAD_NAMES = frozenset({"sq-storage-worker", "sq-quarantine-ticker"})
_ENV = (
    ("BRIDGE_SQ_ENABLED", "1"), ("BRIDGE_SQ_WORKER_INTERVAL_S", "0.05"),
    (RECOVERY_FLAG_ENV, "true"), (RECOVERY_BASE_INTERVAL_ENV, "0.05"),
)


# --- ADAPTER: core.sq_composition ---
class _Runtime(Protocol):
    effects: RuntimeEffects
    _lock: RLock
    _config: ConfigSnapshot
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


def _wrap(patch: pytest.MonkeyPatch, owner: type, name: str,
          hook: Callable[[Callable[[], object]], object]) -> None:
    """Route owner.name through hook(thunk); works for plain and static methods."""
    static = isinstance(inspect.getattr_static(owner, name), staticmethod)
    original = cast("Callable[..., object]", getattr(owner, name))

    def patched(self: object, *args: object, **kwargs: object) -> object:
        bound = original if static else partial(original, self)
        return hook(partial(bound, *args, **kwargs))

    patch.setattr(owner, name, patched)


class _Probe:
    """Fault injection, barriers and an I/O plus lock-ownership spy."""

    def __init__(self) -> None:
        self.bell, self.held, self.release = Condition(), Event(), Event()
        self.fail_fsync = self.hold_fsync = self.hold_save = False
        self.verifies = self.cycles = 0
        self.locks: tuple[object, ...] = ()
        self.io_threads: list[int] = []
        self.violations: list[str] = []

    def ring(self) -> None:
        with self.bell:
            self.bell.notify_all()

    def wait_for(self, predicate: Callable[[], bool]) -> None:
        """Predicates must be lock-free: the worker rings while holding its own locks."""
        with self.bell:
            assert self.bell.wait_for(predicate, _WAIT_S), "barrier timeout"

    def arm(self, *, fail: bool = False, hold_fsync: bool = False, hold_save: bool = False) -> None:
        self.held.clear()
        self.release.clear()
        self.fail_fsync, self.hold_fsync, self.hold_save = fail, hold_fsync, hold_save

    def _io(self, name: str) -> None:
        self.io_threads.append(threading.get_ident())
        if any(cast("Callable[[], bool]", getattr(lock, "_is_owned"))() for lock in self.locks):
            self.violations.append(name)

    def _block(self) -> None:
        self.held.set()
        _ = self.release.wait(_WAIT_S)

    def fsync(self, call: Callable[[], object]) -> object:
        self._io("fsync_dir")
        if self.fail_fsync:
            self.fail_fsync = False
            raise OSError("injected_dir_fsync")
        if self.hold_fsync:
            self.hold_fsync = False
            self._block()
        return call()

    def save(self, call: Callable[[], object]) -> object:
        self._io("save_atomic")
        if self.hold_save:
            self.hold_save = False
            self._block()
        return call()

    def verify(self, call: Callable[[], object]) -> object:
        self._io("verify_unknown")
        self.verifies += 1
        return call()

    def load(self, call: Callable[[], object]) -> object:
        self._io("load")
        return call()

    def publish(self, call: Callable[[], object]) -> object:
        result = call()
        self.ring()
        return result

    def cycle(self, call: Callable[[], object]) -> object:
        try:
            return call()
        finally:
            self.cycles += 1
            self.ring()

    def install(self, patch: pytest.MonkeyPatch) -> None:
        _wrap(patch, HealthBundleStore, "_fsync_dir", self.fsync)
        _wrap(patch, HealthBundleStore, "save_atomic", self.save)
        _wrap(patch, HealthBundleStore, "verify_unknown", self.verify)
        _wrap(patch, HealthBundleStore, "load", self.load)
        _wrap(patch, StorageQueue, "_publish", self.publish)
        _wrap(patch, StorageQueue, "reconcile_once", self.cycle)


def _sq_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name in _THREAD_NAMES and t.is_alive()}


def _writer(runtime: _Runtime) -> BundleWriter:
    bundle = runtime.effects._bundle
    assert bundle is not None
    return bundle


@pytest.fixture
def sq(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[_Runtime, _Probe]]:
    for name, value in _ENV:
        monkeypatch.setenv(name, value)
    probe, before = _Probe(), _sq_threads()
    probe.install(monkeypatch)
    runtime = _new_runtime(tmp_path)
    store = HealthBundleStore(tmp_path / f"health{BUNDLE_SUFFIX}")
    runtime.effects._bundle = rebind_bundle(runtime.effects._bundle, store)
    try:
        runtime.start()
        probe.locks = (runtime._lock, runtime.effects._lock)
        yield runtime, probe
    finally:
        probe.release.set()
        runtime.stop(now_s=time.time())
        for thread in _sq_threads() - before:
            thread.join(_WAIT_S)
        assert not _sq_threads() - before, "orphan SQ threads"


def _commit(runtime: _Runtime, probe: _Probe, n: int) -> BundleWriter:
    writer = _writer(runtime)
    before = writer.worker.acked_seq
    _record(runtime, n)
    probe.wait_for(lambda: writer.worker.acked_seq > before)
    return writer


def _make_unknown(runtime: _Runtime, probe: _Probe, n: int, *, hold: bool = False) -> int:
    """Fail one post-replace dir fsync; hold=True parks the automatic read-back."""
    worker = _writer(runtime).worker
    probe.arm(fail=True, hold_fsync=hold)
    _record(runtime, n)
    if hold:
        assert probe.held.wait(_WAIT_S)
    else:
        probe.wait_for(lambda: worker.commit_unknown)
    assert worker.commit_unknown
    return cast("int", getattr(worker, "_unknown_seq"))


def _disk_seq(writer: BundleWriter) -> int:
    match writer.store.load(now_s=time.time()):
        case BundleState(_, _, _, _, seq):
            return seq
        case _:
            pytest.fail("bundle missing on disk")


def test_runtime_recovers_unknown_commit_automatically(sq: tuple[_Runtime, _Probe]) -> None:
    runtime, probe = sq
    writer = _commit(runtime, probe, 1)
    seq = _make_unknown(runtime, probe, 2, hold=True)
    probe.release.set()
    probe.wait_for(lambda: not writer.worker.commit_unknown)
    assert probe.verifies >= 1 and writer.worker.acked_seq >= seq
    _ = _commit(runtime, probe, 3)
    assert _disk_seq(writer) > seq


def test_rollback_off_on_off(sq: tuple[_Runtime, _Probe], monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, probe = sq
    monkeypatch.setenv(RECOVERY_FLAG_ENV, "false")
    writer = _commit(runtime, probe, 1)
    seq = _make_unknown(runtime, probe, 2)
    target = probe.cycles + _IDLE_CYCLES
    probe.wait_for(lambda: probe.cycles >= target)
    assert writer.worker.commit_unknown and probe.verifies == 0
    monkeypatch.setenv(RECOVERY_FLAG_ENV, "true")
    probe.wait_for(lambda: not writer.worker.commit_unknown)
    verified = probe.verifies
    assert verified >= 1 and writer.worker.acked_seq >= seq
    monkeypatch.setenv(RECOVERY_FLAG_ENV, "false")
    _ = _commit(runtime, probe, 3)
    _ = _make_unknown(runtime, probe, 4)
    later = probe.cycles + _IDLE_CYCLES
    probe.wait_for(lambda: probe.cycles >= later)
    assert writer.worker.commit_unknown and probe.verifies == verified


def test_warm_decide_route_does_no_sq_io_under_locks(sq: tuple[_Runtime, _Probe]) -> None:
    runtime, probe = sq
    writer = _commit(runtime, probe, 1)
    probe.violations.clear()
    _ = _make_unknown(runtime, probe, 2, hold=True)
    mark, me = len(probe.io_threads), threading.get_ident()
    for _index in range(50):
        _route(runtime, 1)
        _route(runtime, 2)
    assert me not in probe.io_threads[mark:]
    probe.release.set()
    probe.wait_for(lambda: not writer.worker.commit_unknown)
    assert probe.violations == []


def test_stop_revokes_and_joins_bundle_worker(sq: tuple[_Runtime, _Probe]) -> None:
    runtime, probe = sq
    writer = _commit(runtime, probe, 1)
    thread = cast("threading.Thread", getattr(writer.worker, "_thread"))
    runtime.stop(now_s=time.time())
    assert writer.worker.is_revoked and not thread.is_alive()


def test_restart_after_clean_stop(sq: tuple[_Runtime, _Probe]) -> None:
    runtime, probe = sq
    old = _commit(runtime, probe, 1)
    runtime.stop(now_s=time.time())
    runtime.start()
    assert _writer(runtime) is not old
    writer = _commit(runtime, probe, 2)
    assert _disk_seq(writer) > old.worker.acked_seq


def test_restart_refused_while_timed_out_worker_alive(sq: tuple[_Runtime, _Probe]) -> None:
    runtime, probe = sq
    _ = _commit(runtime, probe, 1)
    probe.arm(hold_save=True)
    _record(runtime, 2)
    assert probe.held.wait(_WAIT_S)
    runtime._config = replace(runtime._config, ticker_join_timeout_s=_SHORT_JOIN_S)
    runtime.stop(now_s=time.time())
    with pytest.raises(RuntimeError, match="sq_previous_worker_still_alive"):
        runtime.start()
    probe.release.set()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
