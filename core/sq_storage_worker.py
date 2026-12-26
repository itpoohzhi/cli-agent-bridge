"""Coalesced SQ persistence with a single writer and explicit acknowledgements."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import TIMEOUT_MAX, Event, Lock, Thread, current_thread
from typing import Generic, TypeVar

from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEnvelope
from core.sq_mirror_fsm import MirrorSnapshot, apply_mirror_batch

_LOG = logging.getLogger(__name__)
_Payload = TypeVar("_Payload")
_WRITE_FAILURE_THRESHOLD = 10


def _seconds(name: str) -> float:
    default = SQ_THRESHOLD_ENV_DEFAULTS[name]
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if 0 < value <= TIMEOUT_MAX else float(default)


@dataclass(frozen=True, slots=True)
class StorageStatus:
    acked_seq: int
    oldest_unacked_at_s: float | None
    commit_unknown: bool
    consecutive_write_failures: int
    last_successful_flush_at_s: float | None


class StorageWorker(Generic[_Payload]):
    """Queue complete snapshots. Use start() for background writes or flush_once() to drive it."""

    def __init__(
        self, save_fn: Callable[[_Payload], CommitStatus | bool | None], *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._save_fn = save_fn
        self._clock = clock or time.time
        self.interval_s = _seconds("BRIDGE_SQ_WORKER_INTERVAL_S")
        self.fail_closed_after_s = _seconds("BRIDGE_SQ_OLDEST_UNACKED_FAIL_CLOSED_S")
        self._lock = Lock()
        self._wake = Event()
        self._stopping = Event()
        self._idle = Event()
        self._idle.set()
        self._thread: Thread | None = None
        self._pending: tuple[int, _Payload] | None = None
        self._acked_seq = -1
        self._oldest_unacked_at_s: float | None = None
        self._unknown_seq: int | None = None
        self._consecutive_write_failures = 0
        self._last_successful_flush_at_s: float | None = None

    @property
    def status(self) -> StorageStatus:
        with self._lock:
            return StorageStatus(
                self._acked_seq, self._oldest_unacked_at_s, self._unknown_seq is not None,
                self._consecutive_write_failures, self._last_successful_flush_at_s,
            )

    @property
    def acked_seq(self) -> int:
        return self.status.acked_seq

    @property
    def oldest_unacked_at_s(self) -> float | None:
        return self.status.oldest_unacked_at_s

    @property
    def commit_unknown(self) -> bool:
        return self.status.commit_unknown

    def submit(self, seq: int, payload: _Payload, *, now_s: float | None = None) -> None:
        """Replace older pending work without advancing the first unacked timestamp."""
        submitted_at = self._clock() if now_s is None else now_s
        with self._lock:
            if seq <= self._acked_seq or (self._pending is not None and seq <= self._pending[0]):
                return
            self._pending = (seq, payload)
            if self._oldest_unacked_at_s is None:
                self._oldest_unacked_at_s = submitted_at
            self._wake.set()

    def is_fail_closed(self, now_s: float) -> bool:
        status = self.status
        oldest = status.oldest_unacked_at_s
        return status.commit_unknown or (
            oldest is not None and now_s - oldest >= self.fail_closed_after_s
        )

    def _ack(self, seq: int, now_s: float) -> None:
        self._acked_seq = max(self._acked_seq, seq)
        if self._pending is not None and self._pending[0] <= self._acked_seq:
            self._pending = None
            self._oldest_unacked_at_s = None
        self._consecutive_write_failures = 0
        self._last_successful_flush_at_s = now_s

    def mark_reconciled(self, seq: int) -> None:
        """Acknowledge verified read-back covering the uncertain write."""
        now_s = self._clock()
        with self._lock:
            if self._unknown_seq is None or seq < self._unknown_seq:
                return
            self._ack(seq, now_s)
            self._unknown_seq = None
            self._wake.set()

    def _save(self, payload: _Payload) -> CommitStatus:
        try:
            result = self._save_fn(payload)
        except BundleCommitError as exc:
            return exc.status
        except Exception:
            return CommitStatus.ABORTED_BEFORE_REPLACE
        if isinstance(result, CommitStatus):
            return result
        return CommitStatus.ABORTED_BEFORE_REPLACE if result is False else CommitStatus.COMMITTED

    def flush_once(self, now_s: float) -> bool:
        """Try at most one write. A concurrent writer or unknown commit defers the step."""
        return self._flush_once(now_s, background=False)

    def _flush_once(self, now_s: float, *, background: bool) -> bool:
        with self._lock:
            if (background and self._stopping.is_set()) or self._unknown_seq is not None:
                return False
            if self._pending is None:
                return True
            if not self._idle.is_set():
                return False
            seq, payload = self._pending
            self._idle.clear()
        try:
            result = self._save(payload)
            with self._lock:
                if result is CommitStatus.COMMITTED:
                    self._ack(seq, now_s)
                    return True
                if result is CommitStatus.COMMIT_UNKNOWN:
                    self._unknown_seq = seq
                self._consecutive_write_failures += 1
                threshold_crossed = self._consecutive_write_failures == _WRITE_FAILURE_THRESHOLD
            if threshold_crossed:
                _LOG.warning("sq_storage_write_failed seq=%d failures=%d", seq, _WRITE_FAILURE_THRESHOLD)
            return False
        finally:
            self._idle.set()

    def _run(self) -> None:
        while not self._stopping.is_set():
            self._wake.wait(self.interval_s)
            self._wake.clear()
            self._flush_once(self._clock(), background=True)

    def start(self) -> None:
        """Start the background writer once."""
        with self._lock:
            if self._thread is None and not self._stopping.is_set():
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

    def __init__(self, store: HealthBundleStore) -> None:
        self.store = store
        directory = store.path.parent
        self.profile, self.colour = (
            (directory.parent.parent.name, directory.parent.name)
            if directory.name == "admission" else ("local", "local")
        )
        self.worker = StorageWorker(self._save)
        self._projection = MirrorSnapshot({}, {}, {})
        self._seq = 0

    def _save(self, state: BundleState) -> CommitStatus:
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        return self.store.save_atomic(state)

    def submit(
        self, checkpoint: CheckpointEnvelope, deltas: tuple[CacheProjectionDelta, ...],
        now_s: float, max_keys: int,
    ) -> None:
        projection, _ = apply_mirror_batch(self._projection, deltas, now_s, max_keys)
        seq = max(self._seq, self.worker.acked_seq) + 1
        state = BundleState(
            self.profile, self.colour, checkpoint.epoch, checkpoint.boot_id, seq, checkpoint,
            projection.owned, projection.tombstones, projection.fence_epoch or 0,
        )
        self.worker.start()
        self.worker.submit(seq, state, now_s=now_s)
        self._seq, self._projection = seq, projection
