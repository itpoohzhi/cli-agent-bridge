"""Independent SQ ticker and physical cancellation ownership; no constructor I/O."""
# pyright: reportPrivateUsage=false

import logging
import time
from dataclasses import replace
from threading import Event, RLock, Thread, current_thread
from typing import Protocol

from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_checkpoint import HealthCheckpointStore, entries_to_records
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_runtime_effects import RuntimeEffects
from core.sq_scheduler import ProbeScheduler
from core.sq_types import ConfigSnapshot, HealthState, PairKey
from core.sq_writer_lease import check_writer_lease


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

_LOG = logging.getLogger(__name__)


class RuntimeLifecycle:
    """Own one worker, including an incompletely stopped physical attempt."""

    def __init__(self, runtime: RuntimeHost) -> None:
        self.runtime = runtime
        self.stop_event = Event()
        self.drain_event: Event | None = None
        self.thread: Thread | None = None
        self.active: tuple[PairKey, Event] | None = None
        self._control = RLock()
        self._pre_stop_epoch: int | None = None
        self.shutdown_complete = True
        self.last_error: str | None = None

    def cancelled(self) -> bool:
        return self.stop_event.is_set() or (
            self.drain_event is not None and self.drain_event.is_set()
        )

    def cancel_pair(self, pair: PairKey | None = None) -> None:
        """Caller holds runtime lock, also used to install the active handle."""
        if self.active is not None and (pair is None or self.active[0] == pair):
            self.active[1].set()

    def start(self, now_s: float | None = None, drain_event: Event | None = None) -> None:
        """Restore synchronously, then start exactly one named daemon worker."""
        runtime = self.runtime
        with self._control:
            if drain_event is not None:
                self.drain_event = drain_event
            if self.thread is not None and self.thread.is_alive():
                return
            with runtime._lock:
                if runtime._ticking:
                    return
                if runtime._stopped and not self.shutdown_complete:
                    self._finish(time.time() if now_s is None else now_s)
                self._pre_stop_epoch = None
                self.stop_event.clear()
                runtime._stopped = False
            runtime._refresh_wiring()
            with runtime._lock:
                runtime._reload(time.time() if now_s is None else now_s)
                runtime._started = True
            self.shutdown_complete = False
            self.thread = Thread(target=self._run, name="sq-quarantine-ticker", daemon=True)
            self.thread.start()

    def restore(self, now: float) -> None:
        """Reconcile restart generations and expiry before any cache publication."""
        runtime = self.runtime
        saved = runtime.checkpoint.load(now)
        high = max(runtime.mirror.generation_high_water_mark(), saved.epoch if saved else 0)
        runtime.epoch_owner = EpochOwner(initial_epoch=max(high + 1, runtime.epoch_owner.epoch))
        runtime.effects.epoch_owner = runtime.epoch_owner
        if saved is not None:
            runtime.owner.restore_records(tuple(replace(r, epoch=runtime.epoch_owner.epoch,
                state=HealthState.QUARANTINED if r.state is HealthState.PROBING else r.state)
                for r in entries_to_records(saved.records)))
        runtime.owner.update_config(runtime._config, runtime.epoch_owner.epoch, now)
        runtime.projector.freeze(runtime.epoch_owner.epoch)
        runtime.owner.reconcile_expiries(now, runtime.epoch_owner.epoch)
        if not runtime.effects.reproject(now):
            raise RuntimeError("sq_startup_checkpoint_not_persisted")
        runtime._restored = True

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
                runtime.owner.restore_records((replace(record,
                    recovery_generation=record.recovery_generation + 1,
                    state=HealthState.QUARANTINED if record.state is HealthState.PROBING
                    else record.state),))

    def _fence(self, now: float) -> None:
        runtime = self.runtime
        self.stop_event.set()
        self.cancel_pair()
        runtime.scheduler.cancel_all()
        if not runtime._stopped:
            runtime._stopped = True
            runtime._started = False
            self._pre_stop_epoch = runtime.epoch_owner.epoch
            status = check_writer_lease(runtime.checkpoint, runtime.epoch_owner, now)
            if status.foreign_owner:
                _LOG.info("sq_stop_fence_foreign_owner local_epoch=%s disk_epoch=%s",
                          runtime.epoch_owner.epoch, status.disk_epoch)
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
            status = check_writer_lease(runtime.checkpoint, runtime.epoch_owner, now,
                                        min_foreign_epoch=self._pre_stop_epoch)
            if status.foreign_owner:
                _LOG.warning("sq_finish_foreign_owner_skip local_epoch=%s disk_epoch=%s",
                             runtime.epoch_owner.epoch, status.disk_epoch)
                return
            runtime.owner.reconcile_expiries(now, runtime.epoch_owner.epoch)
            runtime.effects.reproject(now, owner_fence_epoch=(
                runtime.epoch_owner.epoch if self._pre_stop_epoch is None else self._pre_stop_epoch))

    def stop(self, now_s: float | None = None) -> bool:
        """Fence completions before join; a timed-out worker retains its lease."""
        runtime = self.runtime
        with self._control:
            self.stop_event.set()
            with runtime._lock:
                self._fence(time.time() if now_s is None else now_s)
                worker = self.thread
            # Never hold runtime state lock while waiting for probe cleanup.
            if worker is not None and worker is not current_thread():
                worker.join(runtime._config.ticker_join_timeout_s)
            self.shutdown_complete = not runtime._ticking and (
                worker is None or worker is current_thread() or not worker.is_alive()
            )
            if not self.shutdown_complete:
                self.last_error = "ticker_shutdown_incomplete"
                _LOG.warning("SQ ticker shutdown incomplete")
                return False
            with runtime._lock:
                self._finish(time.time() if now_s is None else now_s)
            return True
