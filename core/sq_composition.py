"""SQ composition: serialized health, ordered effects and independent lifecycle."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Callable

from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_episode_policy import is_probe_due
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_probe_contract import BackendKind, ProbeBackendAdapter, ProbeTarget, ProbeUnavailable
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_runtime_effects import RuntimeEffects
from core.sq_runtime_lifecycle import RuntimeLifecycle
from core.sq_scheduler import ProbeLease, ProbeScheduler
from core.sq_single_route_gate import SingleRouteProbeGate
from core.sq_storage import build_storage_binding
from core.sq_transition import EventKind, TransitionEvent
from core.sq_types import Decision, Effect, EffectKind, HealthState, Outcome, PairKey

if TYPE_CHECKING:
    from core.sq_probe_wiring import ProbeRegistryWiring

SUCCESS_HOOKS: list[Callable[[str], None]] = []  # подписчики TRAFFIC_SUCCESS (model_id)

def _now(now_s: float | None) -> float:
    return time.time() if now_s is None else now_s

class SlidingQuarantineRuntime:
    """Keep registry/readiness/probe I/O outside the runtime state lock."""

    def __init__(self, config_adapter: SlidingQuarantineConfigAdapter | None = None,
                 cache_path: str | Path | None = None, checkpoint_path: str | Path | None = None,
                 dispatcher: ProbeDispatcher | None = None) -> None:
        """Construct owners without starting background work or writing files."""
        self.config_adapter = config_adapter or SlidingQuarantineConfigAdapter()
        self._config, self.epoch_owner, self._lock = self.config_adapter.current(), EpochOwner(), RLock()
        self.owner = PairHealthOwner(self._config, self.epoch_owner.epoch)
        self.scheduler, self._scheduler_config = ProbeScheduler(self._config), self._config
        self.dispatcher, self._explicit_cache_path, self._explicit_checkpoint_path = dispatcher or ProbeDispatcher(), cache_path, checkpoint_path
        path = Path(cache_path or os.environ.get("BRIDGE_QUOTA_CACHE_PATH") or os.path.expanduser("~/.cache/cli-agent-bridge/sq-quota.json"))
        binding = build_storage_binding(LockedCacheMirror(path, self._config.max_pairs), mirror_path=path, explicit_checkpoint_path=checkpoint_path or None, fallback_checkpoint_path=path, config=self._config)
        self._mirror, self._checkpoint_path, self.checkpoint = binding.mirror, binding.checkpoint_path, binding.checkpoint
        self.projector, self.single_route_gate = CoalescingCacheProjector(), SingleRouteProbeGate()
        self.effects = RuntimeEffects(self.owner, self.epoch_owner, self.checkpoint, self.projector, self.mirror, self._checkpoint_path, self._config, bundle_store=binding.bundle_store)
        self._transports: dict[str, str] = {kind.value: kind.value for kind in BackendKind}
        self._started = self._stopped = self._ticking = self._restored = False
        self.wiring: ProbeRegistryWiring | None = None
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
        if (wiring := self.wiring) is not None:
            wiring.refresh()
            if wiring.cache_path is not None:
                with self._lock:
                    self.mirror.cache_path = wiring.cache_path

    @property
    def mirror(self) -> LockedCacheMirror:
        return self._mirror

    @mirror.setter
    def mirror(self, mirror: LockedCacheMirror) -> None:
        self.bind_storage(mirror)

    def bind_storage(self, mirror: LockedCacheMirror, mirror_path: str | Path | None = None) -> None:
        """Rebind mirror+checkpoint+effects atomically; call before start()."""
        with self._lock:
            mirror_path = self._explicit_cache_path if self._explicit_cache_path is not None else mirror_path
            if mirror_path is not None:
                mirror.cache_path = mirror_path
            binding = build_storage_binding(mirror, mirror_path=mirror_path, explicit_checkpoint_path=self._explicit_checkpoint_path, fallback_checkpoint_path=self._checkpoint_path, config=self._config)
            self._mirror, self._checkpoint_path, self.checkpoint = binding.mirror, binding.checkpoint_path, binding.checkpoint
            self.effects.bind_storage(binding)

    def _apply_config(self, now: float) -> None:
        if (config := self.config_adapter.current()) == self._config:
            return
        disabling = self._config.enabled and not config.enabled
        if disabling:
            self.single_route_gate.clear()
            self.lifecycle.cancel_pair()
            self.epoch_owner.bump("config_off")
        self._config = config
        self.effects.update_config(config)
        effects = self.owner.update_config(config, self.epoch_owner.epoch, now)
        if disabling or (config.enabled and self._restored):
            self._effects(effects, now)

    def _reload(self, now: float) -> bool:
        """Apply one policy snapshot and persist the one-time disable transition."""
        self._apply_config(now)
        if self._config != self._scheduler_config and not self.scheduler.active_leases():
            self.scheduler, self._scheduler_config = ProbeScheduler(self._config), self._config
        if self._config.enabled and not self._restored:
            self.lifecycle.restore(now)
        return self._config.enabled

    def is_enabled(self) -> bool:
        """Resolve the dynamic flag using the same serialized transition path."""
        with self._lock:
            return self._reload(_now(None))

    def _effects(self, effects: tuple[Effect, ...], now: float) -> None:
        """Cancel recovered pairs and delegate ordered persistence/projection."""
        for effect in effects:
            if effect.pair is None or (record := self.owner.snapshot(effect.pair)) is None:
                continue
            if effect.kind is EffectKind.MIRROR_CACHE_CLEAR:
                self.single_route_gate.clear(record.pair)
                self.scheduler.cancel_pair(record.pair)
                self.lifecycle.cancel_pair(record.pair)
            elif effect.kind is EffectKind.SCHEDULE_PROBE:
                self.scheduler.enqueue(record.pair, record.epoch, now, record.recovery_generation)
        self.effects.apply(effects, now)

    def decide_route(self, model_id: str, transport_id: str, now_s: float | None = None) -> Decision:
        """Reconcile expiry effects before publishing the pair admission decision."""
        pair = PairKey(model_id, transport_id)
        with self._lock:
            now = _now(now_s)
            if not self._reload(now):
                return Decision(True, "disabled", self.epoch_owner.epoch, pair, HealthState.LIVE)
            self._effects(self.owner.reconcile_expiries(now, self.epoch_owner.epoch, pair), now)
            return self.owner.decide(pair, now, self.epoch_owner.epoch)

    def record_outcome(self, pair: PairKey, outcome: Outcome,
                       now_s: float | None = None, retry_after_s: float | None = None) -> None:
        """Record traffic only under the enabled policy after expiry recovery."""
        with self._lock:
            now = _now(now_s)
            if not self._reload(now):
                return
            self._effects(self.owner.reconcile_expiries(now, self.epoch_owner.epoch, pair), now)
            kind = EventKind.TRAFFIC_SUCCESS if outcome is Outcome.SUCCESS else EventKind.TRAFFIC_FAILURE
            event = TransitionEvent(kind, now, self.epoch_owner.epoch, outcome, retry_after_s)
            self._effects(self.owner.apply_event(pair, event)[1], now)
        # Released self._lock above first: record_interactive_success takes its own
        # lock (_LIMITER._lock) and must never nest under the runtime lock.
        for hook in SUCCESS_HOOKS if outcome is Outcome.SUCCESS else ():
            hook(pair.model_id)  # вне self._lock: хуки берут собственные локи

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
        try:
            return self._dispatch_leased(lease, target, now_s)
        finally:
            with self._lock:
                if self.lifecycle.active == (lease.pair, target.cancel_event):
                    self.lifecycle.active = None
                scheduler.release(lease.lease_id)

    def _can_start_probe(self, lease: ProbeLease) -> bool:
        if self.lifecycle.cancelled() or not self.epoch_owner.is_current(lease.epoch):
            return False
        previous = self.owner.snapshot(lease.pair)
        return previous is not None and previous.state is HealthState.QUARANTINED

    def _probe_ready(self, now: float, target: ProbeTarget) -> bool:
        return self._reload(now) and not self.lifecycle.cancelled() and not target.cancel_event.is_set()

    def _execute_probe(self, lease: ProbeLease, target: ProbeTarget,
                       probe_now: float, now_s: float | None) -> int:
        try:
            result = self.dispatcher.dispatch(target, probe_now)
        except ProbeUnavailable:
            return int(target.cancel_event.is_set())
        with self._lock:
            now = _now(now_s)
            if (self._probe_ready(now, target) and (result.pair, result.epoch) == (
                    lease.pair, lease.epoch) and self.epoch_owner.accept_probe_result(result)):
                res = replace(result, at_s=now)
                self._effects(self.owner.apply_probe_result(res, lease.recovery_generation)[1], now)
        return 1

    def _dispatch_leased(self, lease: ProbeLease, target: ProbeTarget, now_s: float | None) -> int:
        with self._lock:
            if not self._can_start_probe(lease) or (previous := self.owner.snapshot(lease.pair)) is None:
                return 0
            probe_now, prev_gate = _now(now_s), self.single_route_gate.last_probe_at(lease.pair)
            effective_probe = max(previous.last_probe_at_s, prev_gate)
            if not is_probe_due(replace(previous, last_probe_at_s=effective_probe), probe_now, self._config):
                return 0
            acquired, _ = self.owner.acquire_probe(
                lease.pair, probe_now, lease.epoch, lease.recovery_generation)
            if acquired.state is not HealthState.PROBING:
                return 0
            self.single_route_gate.observe_probe(lease.pair, probe_now)
            self.lifecycle.active = (lease.pair, target.cancel_event)
        try:
            return self._execute_probe(lease, target, probe_now, now_s)
        finally:
            with self._lock:
                if self.owner.snapshot(lease.pair) is acquired:
                    self.owner.restore_records((previous,))
                    self.single_route_gate.restore_probe_at(lease.pair, probe_now, prev_gate)

    def unban(self, pair: PairKey, now_s: float | None = None) -> None:
        """Recover explicitly and synchronously apply durable cache removal."""
        with self._lock:
            now = _now(now_s)
            if self._reload(now):
                self._effects(self.owner.manual_unban(pair, now, self.epoch_owner.epoch)[1], now)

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
        _runtime = runtime = SlidingQuarantineRuntime() if _runtime is None else _runtime
        return runtime

def reset_runtime_for_tests(runtime: SlidingQuarantineRuntime | None = None) -> None:
    """Replace the singleton reference; callers own teardown of the old runtime."""
    global _runtime
    with _RUNTIME_LOCK:
        _runtime = runtime
