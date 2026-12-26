"""Coalesced SQ persistence with a single writer and explicit acknowledgements."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from threading import TIMEOUT_MAX, Thread, current_thread

from core.sq_bundle_receipt import OfferResult
from core.sq_bundle_store import BundleState, CommitStatus, HealthBundleStore
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEnvelope
from core.sq_mirror_fsm import MirrorSnapshot, apply_mirror_batch
from core.sq_storage_queue import PayloadT, RecoveryMetrics, StorageQueue, StorageStatus, UnknownCommit
from core.sq_storage_recovery import RecoveryConfig

__all__ = ["BundleWriter", "RecoveryMetrics", "StorageStatus", "StorageWorker", "UnknownCommit"]


class StorageWorker(StorageQueue[PayloadT]):
    """Queue complete snapshots. Use start() for background writes or flush_once() to drive it."""

    def _wait_timeout_s(self) -> float:
        unknown = self._unknown
        if unknown is None or self._verify_fn is None or not self._idle.is_set() or not self._policy().enabled:
            return self.interval_s
        deadline = unknown.backoff.next_retry_at_s
        return self.interval_s if deadline is None else min(self.interval_s, max(0.0, deadline - self._mono_clock()))

    def _run(self) -> None:
        while not self._stopping.is_set() and not self._revoked:
            self._wake.wait(self._wait_timeout_s())
            self._wake.clear()
            self.reconcile_once(self._clock())
            self.flush_once(self._clock(), background=True)

    def start(self) -> None:
        """Start the background writer once; a warm call does not take the lock."""
        if self._thread is not None:
            return
        with self._lock:
            if self._thread is None and not self._stopping.is_set() and not self._revoked:
                thread = Thread(target=self._run, name="sq-storage-worker", daemon=True)
                thread.start()
                self._thread = thread

    def stop(self, timeout_s: float) -> bool:
        """Stop background attempts within the budget, retaining work for flush_once()."""
        if not math.isfinite(timeout_s) or not 0 <= timeout_s <= TIMEOUT_MAX:
            raise ValueError("timeout_s must be finite and within the threading timeout range")
        deadline = time.monotonic() + timeout_s
        with self._lock:
            self._stopping.set()
            self._wake.set()
            thread = self._thread
        if thread is current_thread():
            return False
        if thread is not None:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        return self._idle.wait(max(0.0, deadline - time.monotonic()))


class BundleWriter:
    """Maintain the latest complete projection for callers that serialize submissions."""

    def __init__(
        self, store: HealthBundleStore, *, binding_token: object | None = None,
        recovery_config: RecoveryConfig | None = None, is_owner_active: Callable[[], bool] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        directory = store.path.parent
        self.profile, self.colour = (
            (directory.parent.parent.name, directory.parent.name)
            if directory.name == "admission" else ("local", "local")
        )
        self.worker: StorageWorker[BundleState] = StorageWorker(
            self._save, binding_token=binding_token, recovery_config=recovery_config, is_owner_active=is_owner_active,
            monotonic_clock=monotonic_clock,
            verify_fn=lambda ticket, confirm, chunk: self.store.verify_unknown(ticket, confirm, chunk_bytes=chunk),
        )
        self._projection = MirrorSnapshot({}, {}, {})
        self._seq = 0

    def _save(self, state: BundleState) -> CommitStatus:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        return self.store.save_atomic(state)

    def _compose(
        self, checkpoint: CheckpointEnvelope, deltas: tuple[CacheProjectionDelta, ...], now_s: float, max_keys: int,
    ) -> tuple[BundleState, MirrorSnapshot]:
        projection, _ = apply_mirror_batch(self._projection, deltas, now_s, max_keys)
        seq = max(self._seq, self.worker.acked_seq) + 1
        state = BundleState(
            self.profile, self.colour, checkpoint.epoch, checkpoint.boot_id, seq, checkpoint,
            projection.owned, projection.tombstones, projection.fence_epoch or 0,
        )
        return state, projection

    def submit(
        self, checkpoint: CheckpointEnvelope, deltas: tuple[CacheProjectionDelta, ...], now_s: float, max_keys: int,
    ) -> None:
        state, projection = self._compose(checkpoint, deltas, now_s, max_keys)
        self.worker.start()
        self.worker.submit(state.seq, state, now_s=now_s)
        self._seq, self._projection = state.seq, projection

    def offer(
        self, checkpoint: CheckpointEnvelope, deltas: tuple[CacheProjectionDelta, ...], now_s: float, max_keys: int,
    ) -> OfferResult:
        """Non-blocking submit; the projection advances only when the queue accepts."""
        if self.worker.is_revoked:
            return OfferResult.REJECTED
        state, projection = self._compose(checkpoint, deltas, now_s, max_keys)
        result = self.worker.try_submit(state.seq, state, now_s=now_s)
        if result is OfferResult.ACCEPTED:
            self._seq, self._projection = state.seq, projection
            self.worker.start()
        return result
