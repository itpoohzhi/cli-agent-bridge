"""SQ composition: serialized health, ordered effects and independent lifecycle."""

import os
import time
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING

from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_checkpoint import HealthCheckpointStore
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_probe_contract import BackendKind, ProbeBackendAdapter, ProbeTarget, ProbeUnavailable
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_runtime_effects import RuntimeEffects
from core.sq_runtime_lifecycle import RuntimeLifecycle
from core.sq_scheduler import ProbeLease, ProbeScheduler
from core.sq_transition import EventKind, TransitionEvent
from core.sq_types import Decision, Effect, EffectKind, HealthState, Outcome, PairKey


if TYPE_CHECKING:
    from core.sq_probe_wiring import ProbeRegistryWiring


def _now(now_s: float | None) -> float:
    return time.time() if now_s is None else now_s


class SlidingQuarantineRuntime:
    """Keep registry/readiness/probe I/O outside the runtime state lock."""

    def __init__(self, config_adapter: SlidingQuarantineConfigAdapter | None = None,
                 cache_path: str | Path | None = None,
                 checkpoint_path: str | Path | None = None,
                 dispatcher: ProbeDispatcher | None = None) -> None:
        """Construct owners without starting background work or writing files."""
        self.config_adapter = config_adapter or SlidingQuarantineConfigAdapter()
        self._config = self.config_adapter.current()
        self.epoch_owner = EpochOwner()
        self.owner = PairHealthOwner(self._config, self.epoch_owner.epoch)
        self.scheduler = ProbeScheduler(self._config)
        self._scheduler_config = self._config
        self.dispatcher = dispatcher or ProbeDispatcher()
        self._explicit_cache_path = cache_path
        path = Path(cache_path or os.environ.get("BRIDGE_QUOTA_CACHE_PATH") or
                    os.path.expanduser("~/.cache/cli-agent-bridge/sq-quota.json"))
        self._mirror = LockedCacheMirror(path, self._config.max_pairs)
        self._checkpoint_path = Path(checkpoint_path or os.environ.get(
            "BRIDGE_SQ_CHECKPOINT_PATH", f"{path}.sq-checkpoint"))
        self.checkpoint = HealthCheckpointStore(self._checkpoint_path, config=self._config)
        self.projector = CoalescingCacheProjector()
        self.effects = RuntimeEffects(self.owner, self.epoch_owner, self.checkpoint,
                                      self.projector, self.mirror, self._checkpoint_path, self._config)
        self._transports: dict[str, str] = {kind.value: kind.value for kind in BackendKind}
        self._lock = RLock()
        self._started = self._stopped = self._ticking = self._restored = False
        self.wiring: "ProbeRegistryWiring | None" = None
        self.lifecycle = RuntimeLifecycle(self)

    def register_transport(self, transport_id: str, backend_kind: str,
                           adapter: ProbeBackendAdapter | None = None) -> None:
        """Keep the transport ID separate from its semantic backend kind."""
        with self._lock:
            if transport_id in self._transports:
                self.lifecycle.invalidate_transport(transport_id)
            self._transports[transport_id] = backend_kind
            if adapter is not None:
                self.dispatcher.register(transport_id, adapter)

    def invalidate_transport(self, transport_id: str) -> None:
        """Cancel stale work and fence completions without releasing its lease."""
        with self._lock:
            self.lifecycle.invalidate_transport(transport_id)

    def _refresh_wiring(self) -> None:
        wiring = self.wiring
        if wiring is not None:
            wiring.refresh()
            if wiring.cache_path is not None:
                with self._lock:
                    self.mirror.cache_path = wiring.cache_path

    @property
    def mirror(self) -> LockedCacheMirror:
        return self._mirror

    @mirror.setter
    def mirror(self, mirror: LockedCacheMirror) -> None:
        if self._explicit_cache_path is not None:
            mirror.cache_path = self._explicit_cache_path
        self._mirror = mirror
        self.effects.mirror = mirror
        self.effects.update_config(self._config)

    def _reload(self, now: float) -> bool:
        """Apply one policy snapshot and persist the one-time disable transition."""
        config = self.config_adapter.current(now)
        if config != self._config:
            disabling = self._config.enabled and not config.enabled
            if disabling:
                self.lifecycle.cancel_pair()
                self.epoch_owner.bump("config_off")
            self._config = config
            self.effects.update_config(config)
            effects = self.owner.update_config(config, self.epoch_owner.epoch, now)
            if disabling or (config.enabled and self._restored):
                self._effects(effects, now)
        if config != self._scheduler_config and not self.scheduler.active_leases():
            self.scheduler = ProbeScheduler(config)
            self._scheduler_config = config
        if config.enabled and not self._restored:
            self.lifecycle.restore(now)
        return config.enabled

    def is_enabled(self) -> bool:
        """Resolve the dynamic flag using the same serialized transition path."""
        with self._lock:
            return self._reload(_now(None))

    def _effects(self, effects: tuple[Effect, ...], now: float) -> None:
        """Cancel recovered pairs and delegate ordered persistence/projection."""
        for effect in effects:
            record = self.owner.snapshot(effect.pair) if effect.pair is not None else None
            if record is None:
                continue
            if effect.kind is EffectKind.MIRROR_CACHE_CLEAR:
                self.scheduler.cancel_pair(record.pair)
                self.lifecycle.cancel_pair(record.pair)
            elif effect.kind is EffectKind.SCHEDULE_PROBE:
                self.scheduler.enqueue(record.pair, record.epoch, now, record.recovery_generation)
        self.effects.apply(effects, now)

    def decide_route(self, model_id: str, transport_id: str,
                     now_s: float | None = None) -> Decision:
        """Reconcile expiry effects before publishing the pair admission decision."""
        pair, now = PairKey(model_id, transport_id), _now(now_s)
        with self._lock:
            if not self._reload(now):
                return Decision(True, "disabled", self.epoch_owner.epoch, pair, HealthState.LIVE)
            self._effects(self.owner.reconcile_expiries(now, self.epoch_owner.epoch, pair), now)
            return self.owner.decide(pair, now, self.epoch_owner.epoch)

    def record_outcome(self, pair: PairKey, outcome: Outcome,
                       now_s: float | None = None, retry_after_s: float | None = None) -> None:
        """Record traffic only under the enabled policy after expiry recovery."""
        now = _now(now_s)
        with self._lock:
            if not self._reload(now):
                return
            self._effects(self.owner.reconcile_expiries(now, self.epoch_owner.epoch, pair), now)
            kind = EventKind.TRAFFIC_SUCCESS if outcome is Outcome.SUCCESS else EventKind.TRAFFIC_FAILURE
            _, effects = self.owner.apply_event(pair, TransitionEvent(
                kind, now, self.epoch_owner.epoch, outcome, retry_after_s))
            self._effects(effects, now)

    def tick(self, now_s: float | None = None) -> int:
        """Reconcile time and dispatch one serialized, bounded probe wave."""
        with self._lock:
            if self._ticking or self._stopped or self.lifecycle.cancelled():
                return 0
            self._ticking = True
        try:
            # Registry discovery is configuration-only and precedes restored cache I/O.
            self._refresh_wiring()
            with self._lock:
                if not self._reload(_now(now_s)):
                    return 0
                now = _now(now_s)
                self._effects(self.owner.reconcile_expiries(now, self.epoch_owner.epoch), now)
                scheduler = self.scheduler
                for pair in self.owner.due_probes(now, self.epoch_owner.epoch):
                    record = self.owner.snapshot(pair)
                    if record is not None:
                        scheduler.enqueue(pair, record.epoch, now, record.recovery_generation)
            count = 0
            for intent in scheduler.queued_intents():
                if count >= self._config.max_concurrent_probes or self.lifecycle.cancelled():
                    break
                with self._lock:
                    target = ProbeTarget(intent.pair, self._transports.get(intent.pair.transport_id,
                        BackendKind.OTHER.value), True, intent.epoch, self._config.probe_deadline_s,
                        self._config.probe_cleanup_s, self._config.probe_max_tokens,
                        response_max_bytes=self._config.probe_response_max_bytes)
                if not self.dispatcher.ready(target):
                    scheduler.cancel_pair(intent.pair)
                    continue
                with self._lock:
                    if self._stopped or self.lifecycle.cancelled() or not self._reload(_now(now_s)):
                        break
                    lease = scheduler.acquire_next(_now(now_s))
                    if lease is None:
                        break
                    if lease.pair != target.pair or lease.epoch != target.epoch:
                        scheduler.release(lease.lease_id)
                        continue
                count += self._dispatch(scheduler, lease, target, now_s)
            with self._lock:
                if self._config.enabled:
                    self.effects.flush(_now(now_s))
            return count
        finally:
            with self._lock:
                self._ticking = False

    def _dispatch(self, scheduler: ProbeScheduler, lease: ProbeLease,
                  target: ProbeTarget, now_s: float | None) -> int:
        """Fence stale completions and retain the lease until physical I/O returns."""
        previous = acquired = None
        try:
            with self._lock:
                if self.lifecycle.cancelled() or not self.epoch_owner.is_current(lease.epoch):
                    return 0
                previous = self.owner.snapshot(lease.pair)
                if previous is None or previous.state is not HealthState.QUARANTINED:
                    return 0
                acquired, _ = self.owner.acquire_probe(lease.pair, _now(now_s), lease.epoch,
                                                       lease.recovery_generation)
                if acquired.state is not HealthState.PROBING:
                    return 0
                self.lifecycle.active = (lease.pair, target.cancel_event)
            try:
                result = self.dispatcher.dispatch(target, _now(now_s))
            except ProbeUnavailable:
                return int(target.cancel_event.is_set())
            with self._lock:
                now = _now(now_s)
                if (self._reload(now) and not self.lifecycle.cancelled()
                        and not target.cancel_event.is_set() and result.pair == lease.pair
                        and result.epoch == lease.epoch and self.epoch_owner.accept_probe_result(result)):
                    _, effects = self.owner.apply_probe_result(replace(result, at_s=now),
                                                               lease.recovery_generation)
                    self._effects(effects, now)
            return 1
        finally:
            with self._lock:
                if previous is not None and self.owner.snapshot(lease.pair) is acquired:
                    self.owner.restore_records((previous,))
                if self.lifecycle.active == (lease.pair, target.cancel_event):
                    self.lifecycle.active = None
                scheduler.release(lease.lease_id)

    def unban(self, pair: PairKey, now_s: float | None = None) -> None:
        """Recover explicitly and synchronously apply durable cache removal."""
        now = _now(now_s)
        with self._lock:
            if self._reload(now):
                _, effects = self.owner.manual_unban(pair, now, self.epoch_owner.epoch)
                self._effects(effects, now)

    def start(self, now_s: float | None = None) -> None:
        """Restore enabled state before starting the independent ticker."""
        self.lifecycle.start(now_s)

    def stop(self, now_s: float | None = None) -> None:
        """Cancel and fence probes before joining the lifecycle worker."""
        self.lifecycle.stop(now_s)


_runtime: SlidingQuarantineRuntime | None = None
_RUNTIME_LOCK = RLock()


def get_runtime() -> SlidingQuarantineRuntime:
    """Lazily construct the singleton without starting background work."""
    global _runtime
    with _RUNTIME_LOCK:
        if _runtime is None:
            _runtime = SlidingQuarantineRuntime()
        return _runtime


def reset_runtime_for_tests(runtime: SlidingQuarantineRuntime | None = None) -> None:
    """Replace the singleton reference; callers own teardown of the old runtime."""
    global _runtime
    with _RUNTIME_LOCK:
        _runtime = runtime
