"""Ordered, bounded SQ persistence; callers serialize owner mutations with apply()."""

from __future__ import annotations

import math
from pathlib import Path
from threading import RLock

from core.sq_cache_lock import CacheLockError, LockedCacheMirror, is_owned_record
from core.sq_cache_projection import CacheProjectionDelta, CoalescingCacheProjector
from core.sq_checkpoint import (
    CheckpointEnvelope,
    HealthCheckpointStore,
    records_to_entries,
)
from core.sq_episode_policy import mirror_ttl_s
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_types import ConfigSnapshot, Effect, EffectKind

class RuntimeEffects:
    """Retain one latest checkpoint and at most configured pair projection intents.

    The runtime applies owner transitions first, then calls apply under its state
    lock. Scheduler/metric effects remain the runtime's responsibility. A failed
    flush raises and retains work; ticks must call flush even without new events.
    Rebinding mirror.cache_path never changes the explicitly captured checkpoint
    path. Startup must reconcile epochs/expiry before calling reproject().
    """

    def __init__(
        self,
        owner: PairHealthOwner,
        epoch_owner: EpochOwner,
        checkpoint: HealthCheckpointStore,
        projector: CoalescingCacheProjector,
        mirror: LockedCacheMirror,
        checkpoint_path: str | Path,
        config: ConfigSnapshot,
    ) -> None:
        self.owner = owner
        self.epoch_owner = epoch_owner
        self.checkpoint = checkpoint
        self.projector = projector
        self.mirror = mirror
        self.checkpoint_path = Path(checkpoint_path)
        self.config = config
        self._pending_checkpoint: CheckpointEnvelope | None = None
        self._force_pending = False
        self._lock = RLock()
        self.last_successful_flush_at_s: float | None = None
        self.last_error: str | None = None
        self.update_config(config)

    def update_config(self, config: ConfigSnapshot) -> None:
        """Apply capacity and lock settings without dropping retained work."""
        with self._lock:
            self.config = config
            self.projector.set_capacity(config.max_pairs)
            self.mirror.max_keys = config.max_pairs
            self.mirror.file_lock_timeout_s = config.file_lock_timeout_s
            self.mirror.file_lock_poll_s = config.file_lock_poll_s

    def _capture(self, now_s: float) -> None:
        stamp = self.epoch_owner.current()
        records = self.owner.snapshots()
        if len(records) > self.config.max_pairs:
            raise ValueError("SQ checkpoint pending capacity exceeded")
        self._pending_checkpoint = CheckpointEnvelope(
            stamp.boot_id, stamp.epoch, now_s, records_to_entries(records)
        )

    def _enqueue_mirror_effect(self, effect: Effect) -> None:
        if effect.kind not in (
            EffectKind.MIRROR_CACHE_SET,
            EffectKind.MIRROR_CACHE_CLEAR,
        ):
            return
        self._force_pending = True
        record = self.owner.snapshot(effect.pair) if effect.pair is not None else None
        if record is None:
            return
        stamp = self.epoch_owner.current()
        if effect.kind is EffectKind.MIRROR_CACHE_SET:
            expires_at = effect.at_s + max(
                effect.ttl_s,
                mirror_ttl_s(record.quarantine_until_s, effect.at_s, self.config),
            )
            accepted = self.projector.enqueue_set(
                record.pair,
                expires_at,
                stamp.boot_id,
                stamp.epoch,
                record.version,
            )
        else:
            accepted = self.projector.enqueue_clear(
                record.pair,
                stamp.boot_id,
                stamp.epoch,
                record.version,
            )
        if not accepted:
            self.last_error = "projection_enqueue_rejected"
            raise CacheLockError(self.last_error)

    def apply(self, effects: tuple[Effect, ...], now_s: float) -> bool:
        """Capture updated owner state; quarantine/recovery force a durable flush."""
        with self._lock:
            durable = any(
                effect.kind
                in (
                    EffectKind.PERSIST_CHECKPOINT,
                    EffectKind.MIRROR_CACHE_SET,
                    EffectKind.MIRROR_CACHE_CLEAR,
                )
                for effect in effects
            )
            if durable:
                self._capture(now_s)
            for effect in effects:
                self._enqueue_mirror_effect(effect)
            return self.flush(now_s)

    def reproject(self, now_s: float) -> bool:
        """Persist reconciled startup state before publishing sets and LIVE clears."""
        with self._lock:
            self._capture(now_s)
            self._force_pending = True
            try:
                self.projector.reproject(
                    self.owner.snapshots(),
                    self.epoch_owner.current(),
                    now_s=now_s,
                    config=self.config,
                )
            except Exception:
                self.last_error = "projection_enqueue_failed"
                raise
            return self.flush(now_s, force=True)

    def flush(self, now_s: float, *, force: bool = False) -> bool:
        """Retry pending work; return False for deferred or stale checkpoint saves."""
        if not math.isfinite(now_s):
            raise ValueError("now_s must be finite")
        with self._lock:
            pending = self._pending_checkpoint
            if pending is not None:
                last = self.last_successful_flush_at_s
                if (
                    not force
                    and not self._force_pending
                    and last is not None
                    and now_s - last < self.config.checkpoint_flush_interval_s
                ):
                    return False
                try:
                    self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                    if not self.checkpoint.save(pending):
                        self.last_error = "checkpoint_save_rejected"
                        return False
                except Exception:
                    self.last_error = "checkpoint_save_failed"
                    raise
                self.last_successful_flush_at_s = now_s
                self._pending_checkpoint = None
                self._force_pending = False
            deltas = self.projector.drain(self.config.max_pairs)
            if deltas:
                try:
                    self.mirror.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    result = self.mirror.apply_deltas(deltas, now_s)
                    if result.rejected and not self._confirms(deltas, now_s):
                        raise CacheLockError("SQ cache projection rejected")
                except Exception:
                    for delta in deltas:
                        self.projector.enqueue_delta(delta)
                    self.last_error = "cache_publication_failed"
                    raise
            self.last_error = None
            return True

    def _confirms(self, deltas: tuple[CacheProjectionDelta, ...], now_s: float) -> bool:
        """Recognize retries after publication succeeded but its caller saw failure."""
        active = self.mirror.read_active(now_s)
        for delta in deltas:
            record = active.get(delta.cache_key)
            if record is not None and not is_owned_record(record):
                continue
            if delta.action == "clear" or delta.expires_at_s <= now_s:
                if record is not None:
                    return False
            elif record is None or any(
                record.get(field) != value
                for field, value in (
                    ("mirror_boot_id", delta.boot_id),
                    ("mirror_epoch", delta.epoch),
                    ("mirror_version", delta.pair_version),
                    ("expires_at", delta.expires_at_s),
                    ("reason", delta.reason),
                )
            ):
                return False
        return True
