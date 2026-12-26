"""Barriered regressions for the SQ recovery rework.

RW-01: detached restore reserves the IO slot, blocks retire and releases the slot on error.
RW-02: rebind re-fences on a new owner guard, and stop/restart preserves the guard.
RW-03: stop revokes before fencing and prevents runtime and direct storage swaps during stop.
RW-04: recovery backoff follows the monotonic clock and ignores wall-clock jumps.
RW-05: readback acceptance takes a distinct but equal ticket instance.
RW-06: a restore ending in COMMIT_UNKNOWN records bundle_commit_unknown as the last error.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread

import pytest

from core.sq_bundle_lifecycle import make_bundle_writer, rebind_bundle
from core.sq_bundle_receipt import DurableReadback, RecoveryResult, RecoveryTicket
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_cache_lock import LockedCacheMirror
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_storage import BUNDLE_SUFFIX, build_storage_binding
from core.sq_storage_queue import StorageQueue
from core.sq_storage_recovery import RecoveryConfig

NOW = 1_800_000_000.0
WAIT_S = 5.0
POLICY = RecoveryConfig(enabled=True, chunk_bytes=1024, base_interval_s=1.0, max_backoff_s=60.0)
Accept = Callable[[DurableReadback], bool]
Verify = Callable[[RecoveryTicket, Accept, int], RecoveryResult]


def _active() -> bool:
    return True


def _store(tmp_path: Path) -> HealthBundleStore:
    return HealthBundleStore(tmp_path / f"sq{BUNDLE_SUFFIX}")


def _bound_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[SlidingQuarantineRuntime, HealthBundleStore]:
    monkeypatch.setenv("BRIDGE_SQ_ENABLED", "1")
    tmp_path.mkdir(parents=True, exist_ok=True)
    cache, checkpoint = tmp_path / "cooldown.json", tmp_path / f"sq{BUNDLE_SUFFIX}"
    runtime = SlidingQuarantineRuntime(cache_path=cache, checkpoint_path=checkpoint)
    binding = build_storage_binding(
        LockedCacheMirror(cache, runtime._config.max_pairs), mirror_path=cache,
        explicit_checkpoint_path=checkpoint, fallback_checkpoint_path=checkpoint,
        config=runtime._config,
    )
    runtime.effects.bind_storage_fenced(binding, is_owner_active=_active)
    assert binding.bundle_store is not None
    return runtime, binding.bundle_store


@pytest.mark.parametrize("outcome", [CommitStatus.COMMIT_UNKNOWN, CommitStatus.COMMITTED])
def test_rw01_detached_restore_reserves_io_slot_blocking_retire_and_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: CommitStatus,
) -> None:
    runtime, _ = _bound_runtime(tmp_path, monkeypatch)
    bundle = runtime.effects._bundle
    assert bundle is not None
    seq, projection = bundle._seq, bundle._projection
    entered, release = Event(), Event()
    errors: list[CommitStatus] = []
    real_save = HealthBundleStore.save_atomic
    def gated(store: HealthBundleStore, state: BundleState) -> CommitStatus:
        entered.set()
        assert release.wait(WAIT_S)
        return real_save(store, state) if outcome is CommitStatus.COMMITTED else outcome
    def restore() -> None:
        try:
            runtime.lifecycle.restore(NOW)
        except BundleCommitError as exc:
            errors.append(exc.status)
    monkeypatch.setattr(HealthBundleStore, "save_atomic", gated)
    thread = Thread(target=restore, daemon=True)
    try:
        thread.start()
        assert entered.wait(WAIT_S)
        assert runtime.effects._lock.acquire(blocking=False)
        runtime.effects._lock.release()
        assert bundle.worker.try_retire_if_clean() is False
        assert bundle.worker.try_reserve_io() is False
    finally:
        release.set()
        thread.join(WAIT_S)
    assert not thread.is_alive()
    assert bundle.worker._idle.is_set() is True
    if outcome is CommitStatus.COMMITTED:
        assert errors == [] and bundle._seq == seq + 1
    else:
        assert errors == [outcome]
        assert runtime.effects.last_error == "bundle_commit_unknown"
        assert bundle._seq == seq and bundle._projection is projection


def test_rw02_rebind_refences_on_new_owner_guard_and_stop_restart_preserves_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def guard2() -> bool:
        return True

    first = make_bundle_writer(_store(tmp_path), is_owner_active=_active)
    second = rebind_bundle(
        first, first.store, binding_token=first.worker.binding_token, is_owner_active=guard2,
    )
    assert second is not None and second is not first
    assert second.worker.owner_active_guard is guard2

    runtime, _ = _bound_runtime(tmp_path / "runtime", monkeypatch)
    try:
        runtime.start(NOW)
        before = runtime.effects._bundle
        runtime.stop(NOW)
        runtime.start(NOW)
        after = runtime.effects._bundle
        assert after is not None and after is not before
        assert after.worker.owner_active_guard is _active
    finally:
        runtime.stop(NOW)


def test_rw03_stop_revokes_binding_before_fence_lease_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _ = _bound_runtime(tmp_path, monkeypatch)
    order, revoked_at_fence = list[str](), list[bool]()
    try:
        runtime.start(NOW)
        bundle = runtime.effects._bundle
        assert bundle is not None
        real_fence, real_revoke = runtime.lifecycle._fence, bundle.worker.revoke_binding
        def revoke() -> None:
            if "revoke" not in order:  # worker.stop() may revoke again, idempotently
                order.append("revoke")
            real_revoke()
        def fence(now: float) -> None:
            revoked_at_fence.append(bundle.worker.is_revoked)
            order.append("fence")
            real_fence(now)
        monkeypatch.setattr(bundle.worker, "revoke_binding", revoke)
        monkeypatch.setattr(runtime.lifecycle, "_fence", fence)
        runtime.stop(NOW)
        assert order == ["revoke", "fence"] and revoked_at_fence == [True]
    finally:
        runtime.stop(NOW)


def _bind_thread(runtime: SlidingQuarantineRuntime, other: Path) -> tuple[Thread, Event, list[bool]]:
    mirror = LockedCacheMirror(other, runtime._config.max_pairs)
    calling, flags = Event(), list[bool]()
    def bind() -> None:
        flags.append(runtime._lock.acquire(blocking=False))
        if flags[0]:
            runtime._lock.release()
        calling.set()
        runtime.bind_storage(mirror, mirror_path=other)
        flags.append(True)
    return Thread(target=bind, daemon=True), calling, flags


def test_rw03_stop_blocks_concurrent_bind_storage_swap_until_after_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _ = _bound_runtime(tmp_path, monkeypatch)
    thread, calling, flags = _bind_thread(runtime, tmp_path / "other-cooldown.json")
    try:
        runtime.start(NOW)
        bundle = runtime.effects._bundle
        assert bundle is not None
        real_fence, real_revoke, fenced = runtime.lifecycle._fence, bundle.worker.revoke_binding, Event()
        def revoke() -> None:
            real_revoke()
            patch.setattr(bundle.worker, "revoke_binding", real_revoke)
            thread.start()
            assert calling.wait(WAIT_S)
            thread.join(0.2)
            assert thread.is_alive()
        def fence(now: float) -> None:
            assert bundle.worker.is_revoked and thread.is_alive() and runtime.effects._bundle is bundle
            real_fence(now)
            assert bundle.worker.is_revoked and thread.is_alive() and runtime.effects._bundle is bundle
            fenced.set()
        with monkeypatch.context() as patch:
            patch.setattr(bundle.worker, "revoke_binding", revoke)
            patch.setattr(runtime.lifecycle, "_fence", fence)
            runtime.stop(NOW)
        thread.join(WAIT_S)
        assert fenced.is_set() and flags == [False, True] and not thread.is_alive()
        assert runtime.effects._bundle is not bundle
    finally:
        if thread.ident is not None:
            thread.join(WAIT_S)
        runtime.stop(NOW)


def test_rw03_direct_effects_bind_storage_refused_during_stop_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _ = _bound_runtime(tmp_path, monkeypatch)
    other, checkpoint = tmp_path / "other-cooldown.json", tmp_path / f"other{BUNDLE_SUFFIX}"
    binding = build_storage_binding(
        LockedCacheMirror(other, runtime._config.max_pairs), mirror_path=other,
        explicit_checkpoint_path=checkpoint, fallback_checkpoint_path=checkpoint, config=runtime._config,
    )
    try:
        runtime.start(NOW)
        bundle = runtime.effects._bundle
        assert bundle is not None and binding.bundle_store is not None
        real_fence, fenced = runtime.lifecycle._fence, Event()
        def fence(now: float) -> None:
            with pytest.raises(RuntimeError, match="sq_storage_stop_fenced"):
                runtime.effects.bind_storage(binding)
            assert runtime.effects._bundle is bundle
            real_fence(now)
            fenced.set()
        with monkeypatch.context() as patch:
            patch.setattr(runtime.lifecycle, "_fence", fence)
            runtime.stop(NOW)
        assert fenced.is_set()
        runtime.effects.bind_storage(binding)
        rebound = runtime.effects._bundle
        assert rebound is not None and rebound.store is binding.bundle_store
    finally:
        runtime.stop(NOW)


def _unknown_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verify: Verify,
    wall: list[float], mono: list[float],
) -> StorageQueue[BundleState]:
    """Real store write whose directory fsync fails, yielding a real WriteReceipt."""
    runtime, store = _bound_runtime(tmp_path, monkeypatch)
    runtime.lifecycle.restore(NOW)
    state = store.load(now_s=NOW)
    assert state is not None
    payload = replace(state, seq=state.seq + 1)
    queue: StorageQueue[BundleState] = StorageQueue(
        store.save_atomic, clock=lambda: wall[0], monotonic_clock=lambda: mono[0],
        verify_fn=verify, recovery_config=POLICY,
    )
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("injected directory fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    queue.submit(payload.seq, payload)
    assert queue.flush_once(wall[0]) is False
    assert queue.commit_unknown and queue._unknown is not None
    return queue


def test_rw04_backoff_uses_monotonic_clock_ignoring_wall_clock_jumps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall, mono = [NOW], [100.0]
    def verify(ticket: RecoveryTicket, accept: Accept, chunk: int) -> RecoveryResult:
        return RecoveryResult.IO_ERROR
    queue = _unknown_queue(tmp_path, monkeypatch, verify, wall, mono)
    wall[0] -= 3600.0
    mono[0] += 1.0
    assert queue.reconcile_once(wall[0]) is RecoveryResult.IO_ERROR
    assert queue.recovery_metrics.attempts == 1
    wall[0] = NOW + 3600.0
    mono[0] += 0.5
    assert queue.reconcile_once(wall[0]) is None
    assert queue.recovery_metrics.attempts == 1


def test_rw05_accept_readback_accepts_distinct_equal_ticket_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall, mono = [NOW], [100.0]
    accepted: list[bool] = []
    def verify(ticket: RecoveryTicket, accept: Accept, chunk: int) -> RecoveryResult:
        clone = RecoveryTicket(ticket.binding_token, ticket.attempt_token, ticket.receipt)
        assert clone is not ticket
        accepted.append(accept(DurableReadback(clone)))
        return RecoveryResult.ACKED
    queue = _unknown_queue(tmp_path, monkeypatch, verify, wall, mono)
    unknown = queue._unknown
    assert unknown is not None
    mono[0] += 1.0
    assert queue.reconcile_once(wall[0]) is RecoveryResult.ACKED
    assert accepted == [True]
    assert queue._unknown is None and not queue.commit_unknown
    assert queue.acked_seq == unknown.seq
