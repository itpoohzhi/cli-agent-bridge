"""Independent SQ ticker and physical cancellation ownership; no constructor I/O."""
# pyright: reportPrivateUsage=false
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from threading import Event, RLock, Thread, current_thread
from typing import Protocol

from core.sq_bundle_lifecycle import commit_bundle_plan, load_bundle_state, prepare_bundle_commit, rebind_bundle
from core.sq_bundle_store import BundleCommitError, CommitStatus
from core.sq_cache_lock import CacheLockError, LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta, CoalescingCacheProjector
from core.sq_checkpoint import (CheckpointCorruptError, CheckpointEnvelope, HealthCheckpointStore,
                                entries_to_records, records_to_entries)
from core.sq_epoch import EpochOwner
from core.sq_flush import clamp_checkpoint_saved_at
from core.sq_health_owner import PairHealthOwner
from core.sq_runtime_effects import RuntimeEffects
from core.sq_scheduler import ProbeScheduler
from core.sq_storage import BUNDLE_SUFFIX
from core.sq_storage_worker import BundleWriter
from core.sq_types import ConfigSnapshot, HealthState, PairKey
from core.sq_writer_lease import check_writer_lease

_LOG = logging.getLogger(__name__)

class RuntimeHost(Protocol):
    _config: ConfigSnapshot
    _lock: RLock
    _started: bool
    _stopped: bool
    _ticking: bool
    _restored: bool
    scheduler: ProbeScheduler
    _transports: dict[str, str]
    epoch_owner: EpochOwner
    owner: PairHealthOwner
    effects: RuntimeEffects
    checkpoint: HealthCheckpointStore
    projector: CoalescingCacheProjector
    @property
    def mirror(self) -> LockedCacheMirror: ...
    def _refresh_wiring(self) -> None: ...
    def _reload(self, now: float) -> bool: ...
    def tick(self, now_s: float | None = None) -> int: ...

def _writer_alive(bundle: BundleWriter) -> bool:
    thread: object = getattr(bundle.worker, "_thread", None) or getattr(bundle.worker, "thread", None)
    return isinstance(thread, Thread) and thread.is_alive()

@dataclass(frozen=True, slots=True)
class _RestoreCandidate:
    """A restored generation the runtime cannot see until its commit is confirmed."""
    epoch_owner: EpochOwner
    owner: PairHealthOwner
    projector: CoalescingCacheProjector
    envelope: CheckpointEnvelope
    deltas: tuple[CacheProjectionDelta, ...]

class RuntimeLifecycle:
    """Own one worker, including an incompletely stopped physical attempt."""
    def __init__(self, runtime: RuntimeHost) -> None:
        self.runtime, self.stop_event = runtime, Event()
        self.drain_event: Event | None = None
        self.thread: Thread | None = None
        self.active: tuple[PairKey, Event] | None = None
        self._control, self._restore_lock = RLock(), RLock()
        self._timed_out_bundle_worker: BundleWriter | None = None
        self._pre_stop_epoch: int | None = None
        self.shutdown_complete, self._starting = True, False
        self.last_error: str | None = None
    def cancelled(self) -> bool:
        return self.stop_event.is_set() or (self.drain_event is not None and self.drain_event.is_set())
    def cancel_pair(self, pair: PairKey | None = None) -> None:
        """Caller holds runtime lock, also used to install the active handle."""
        if self.active is not None and (pair is None or self.active[0] == pair):
            self.active[1].set()
    def start(self, now_s: float | None = None, drain_event: Event | None = None) -> None:
        """Restore synchronously, then start exactly one named daemon worker."""
        runtime, effects = self.runtime, self.runtime.effects
        with self._control:
            if drain_event is not None:
                self.drain_event = drain_event
            if self.thread is not None and self.thread.is_alive():
                return
            if self._timed_out_bundle_worker is not None and _writer_alive(self._timed_out_bundle_worker):
                raise RuntimeError("sq_previous_worker_still_alive")
            effects.end_stop_fence()
            with effects._lock:
                bundle = effects._bundle
                if bundle is not None and bundle.worker.is_revoked:
                    effects._bundle = rebind_bundle(bundle, bundle.store, is_owner_active=getattr(bundle.worker, "owner_active_guard", None))
            with runtime._lock:
                if runtime._ticking:
                    return
                if runtime._stopped and not self.shutdown_complete:
                    self._finish(time.time() if now_s is None else now_s)
                self.stop_event.clear()
                self._pre_stop_epoch, runtime._stopped = None, False
            self._starting = True
            try:
                runtime._refresh_wiring()
                runtime._reload(time.time() if now_s is None else now_s)
            finally:
                self._starting = False
            with effects._lock:
                bundle = effects._bundle
                if (bundle is not None and runtime._restored and not _writer_alive(bundle)
                        and not runtime._stopped and not bundle.worker.is_revoked):
                    bundle.worker.start()
            with runtime._lock:
                runtime._started = True
            self.shutdown_complete = False
            self.thread = Thread(target=self._run, name="sq-quarantine-ticker", daemon=True)
            self.thread.start()
    def restore(self, now: float) -> None:
        """Commit a restored generation, then adopt it; a failure leaves the runtime closed."""
        runtime, effects, before = self.runtime, self.runtime.effects, self.runtime._restored
        with self._restore_lock:  # holder never takes runtime._lock, so lazy callers may wait here
            if runtime._restored and not before:
                return
            with effects._lock:
                bundle = effects._bundle
                if bundle is None:
                    saved = runtime.checkpoint.load(now)
                    high = max(runtime.mirror.generation_high_water_mark(), saved.epoch if saved else 0)
                    candidate = self._prepare(saved, high, now)
                    self._commit_split(candidate, now)
                    self._adopt(candidate, now)
                    return
            self._restore_bundle(bundle, now)
    def _restore_bundle(self, bundle: BundleWriter, now: float) -> None:
        """Load and commit without effects._lock; a rebound writer aborts the restore."""
        runtime, effects = self.runtime, self.runtime.effects
        state = load_bundle_state(bundle, now)
        saved = state.checkpoint if state is not None else (
            None if bundle.store.path == effects.checkpoint_path else runtime.checkpoint.load(now))
        high = max(runtime.mirror.generation_high_water_mark(), saved.epoch if saved else 0, state.epoch if state else 0)
        with effects._lock:
            if effects._bundle is not bundle:
                raise RuntimeError("sq_bundle_rebound_during_restore")
            candidate = self._prepare(saved, high, now)
            plan = prepare_bundle_commit(bundle, state, candidate.envelope, candidate.deltas, now, runtime._config.max_pairs)
            if not bundle.worker.try_reserve_io():
                raise RuntimeError("sq_bundle_writer_busy")
        try:
            commit_bundle_plan(plan, adopt_projection=False)
        except BundleCommitError as exc:
            with effects._lock:
                effects.last_error = "bundle_commit_unknown" if exc.status is CommitStatus.COMMIT_UNKNOWN else "bundle_save_failed"
            raise
        else:
            with effects._lock:
                if effects._bundle is not bundle:
                    raise RuntimeError("sq_bundle_rebound_during_restore")
                bundle._seq, bundle._projection = plan.target_seq, plan.projection
                self._adopt(candidate, now)
        finally:
            bundle.worker.release_io()
        with effects._lock:
            if effects._bundle is bundle and not (self._starting or runtime._stopped or bundle.worker.is_revoked):
                plan.bundle.worker.start()
    def _prepare(self, saved: CheckpointEnvelope | None, high: int, now: float) -> _RestoreCandidate:
        """Reconcile generations and expiry in detached owners; only a probe can recover a pair."""
        runtime, config = self.runtime, self.runtime._config
        epoch_owner = EpochOwner(initial_epoch=max(high + 1, runtime.epoch_owner.epoch))
        stamp = epoch_owner.current()
        owner = PairHealthOwner(config, stamp.epoch)
        if callable(getattr(runtime.owner, "quota_expires_fn", None)):
            owner.set_quota_expires_fn(runtime.owner.quota_expires_fn)
        if callable(getattr(runtime.owner, "persist_quota_hold_fn", None)):
            owner.set_persist_quota_hold_fn(runtime.owner.persist_quota_hold_fn)
        owner.restore_records(runtime.owner.snapshots())
        if saved is not None:
            owner.restore_records(tuple(replace(r, epoch=stamp.epoch, state=HealthState.QUARANTINED if r.state is HealthState.PROBING else r.state) for r in entries_to_records(saved.records)))
        owner.hydrate_quota_holds(now)
        owner.update_config(config, stamp.epoch, now)
        owner.reconcile_expiries(now, stamp.epoch)
        records = owner.snapshots()
        projector = CoalescingCacheProjector(config.max_pairs)
        projector.freeze(stamp.epoch)
        projector.reproject(records, stamp, now_s=now, config=config)
        envelope = CheckpointEnvelope(stamp.boot_id, stamp.epoch, clamp_checkpoint_saved_at(now, records), records_to_entries(records))
        return _RestoreCandidate(epoch_owner, owner, projector, envelope, projector.drain(config.max_pairs))
    def _commit_split(self, candidate: _RestoreCandidate, now: float) -> None:
        """Publish the mirror first: a failure there must not advance the checkpoint epoch."""
        runtime, effects, deltas = self.runtime, self.runtime.effects, candidate.deltas
        if effects.checkpoint_path.name.endswith(BUNDLE_SUFFIX):
            raise RuntimeError("SQ bundle storage must be bound before writing a v2 path")
        effects.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if deltas:
                runtime.mirror.cache_path.parent.mkdir(parents=True, exist_ok=True)
                if runtime.mirror.apply_deltas(deltas, now).rejected and not effects._confirms(deltas, now):
                    raise CacheLockError("SQ cache projection rejected")
        except Exception:
            effects.last_error = "cache_publication_failed"
            raise
        try:
            persisted = runtime.checkpoint.save(candidate.envelope)
        except Exception as exc:
            effects.last_error = "checkpoint_save_failed"
            if isinstance(exc, CheckpointCorruptError):
                raise RuntimeError("sq_startup_checkpoint_not_persisted") from exc
            raise
        if not persisted:
            effects.last_error = "checkpoint_save_rejected"
            raise RuntimeError("sq_startup_checkpoint_not_persisted")
    def _adopt(self, candidate: _RestoreCandidate, now: float) -> None:
        """Swap in the committed generation; plain assignments cannot fail halfway."""
        runtime, effects = self.runtime, self.runtime.effects
        runtime.epoch_owner = effects.epoch_owner = candidate.epoch_owner
        runtime.owner = effects.owner = candidate.owner
        runtime.projector = effects.projector = candidate.projector
        effects._pending_checkpoint = effects._owner_fence_epoch = effects.last_error = None
        effects._force_pending = effects._needs_reconcile = False
        effects.last_successful_flush_at_s, runtime._restored = now, True
    def _run(self) -> None:
        runtime = self.runtime
        while not self.stop_event.wait(runtime._config.tick_interval_s):
            try:
                if self.cancelled():
                    with runtime._lock:
                        self._fence(time.time())
                        self._finish(time.time())
                    break
                runtime.tick()
            except Exception as exc:
                self.last_error = type(exc).__name__
                _LOG.warning("SQ ticker step failed: %s", self.last_error)
    def invalidate_transport(self, transport_id: str) -> None:
        """Fence replaced bindings without releasing a running physical lease."""
        runtime = self.runtime
        runtime._transports.pop(transport_id, None)
        runtime.scheduler.cancel_transport(transport_id)
        for record in runtime.owner.snapshots():
            if record.pair.transport_id == transport_id:
                self.cancel_pair(record.pair)
                runtime.owner.restore_records((replace(record, recovery_generation=record.recovery_generation + 1,
                    state=HealthState.QUARANTINED if record.state is HealthState.PROBING else record.state),))
    def _fence(self, now: float) -> None:
        runtime = self.runtime
        self.stop_event.set()
        self.cancel_pair()
        runtime.scheduler.cancel_all()
        if not runtime._stopped:
            runtime._stopped, runtime._started = True, False
            self._pre_stop_epoch = runtime.epoch_owner.epoch
            status = check_writer_lease(runtime.checkpoint, runtime.epoch_owner, now)
            if status.foreign_owner:
                _LOG.info("sq_stop_fence_foreign_owner local_epoch=%s disk_epoch=%s", runtime.epoch_owner.epoch, status.disk_epoch)
                return
            runtime.epoch_owner.bump("stop")
            runtime.owner.update_config(runtime._config, runtime.epoch_owner.epoch, now)
    def _finish(self, now: float) -> None:
        runtime = self.runtime
        for record in runtime.owner.snapshots():
            if record.state is HealthState.PROBING:
                runtime.owner.restore_records((replace(record, state=HealthState.QUARANTINED,
                    recovery_generation=record.recovery_generation + 1),))
        if runtime._config.enabled and runtime._restored:
            status = check_writer_lease(runtime.checkpoint, runtime.epoch_owner, now, min_foreign_epoch=self._pre_stop_epoch)
            if status.foreign_owner:
                _LOG.warning("sq_finish_foreign_owner_skip local_epoch=%s disk_epoch=%s", runtime.epoch_owner.epoch, status.disk_epoch)
                return
            runtime.owner.reconcile_expiries(now, runtime.epoch_owner.epoch)
            if runtime.effects._bundle is None:  # bundle I/O never runs synchronously under runtime._lock
                runtime.effects.reproject(now, owner_fence_epoch=(
                    runtime.epoch_owner.epoch if self._pre_stop_epoch is None else self._pre_stop_epoch))
    def stop(self, now_s: float | None = None) -> bool:
        """Fence completions before join; a timed-out worker retains its lease."""
        runtime = self.runtime
        with self._control:
            deadline = time.monotonic() + runtime._config.ticker_join_timeout_s
            self.stop_event.set()
            with runtime._lock:
                bundle = runtime.effects.begin_stop_fence()
                try:
                    self._fence(time.time() if now_s is None else now_s)
                finally:
                    runtime.effects.end_stop_fence()
                worker = self.thread
            # Never hold runtime state lock while waiting for probe or writer cleanup.
            if worker is not None and worker is not current_thread():
                worker.join(max(0.0, deadline - time.monotonic()))
            ticker_done = not runtime._ticking and (worker is None or worker is current_thread() or not worker.is_alive())
            stopped: object = True if bundle is None else bundle.worker.stop(max(0.0, deadline - time.monotonic()))
            bundle_done = bundle is None or (stopped is not False and not _writer_alive(bundle))
            self._timed_out_bundle_worker = None if bundle_done else bundle
            self.shutdown_complete = ticker_done and bundle_done
            if not self.shutdown_complete:
                self.last_error = "bundle_shutdown_incomplete" if ticker_done else "ticker_shutdown_incomplete"
                _LOG.warning("SQ %s shutdown incomplete", "bundle" if ticker_done else "ticker")
                return False
            with runtime._lock:
                self._finish(time.time() if now_s is None else now_s)
            return True
