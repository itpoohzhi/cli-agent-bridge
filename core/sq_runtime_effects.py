"""Ordered, bounded SQ persistence; callers serialize owner mutations with apply()."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from pathlib import Path
from threading import RLock

from core.sq_bundle_lifecycle import bundle_status_error, rebind_bundle
from core.sq_bundle_receipt import OfferResult
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_cache_lock import CacheLockError, LockedCacheMirror, is_owned_record
from core.sq_cache_projection import CacheProjectionDelta, CoalescingCacheProjector
from core.sq_checkpoint import (CheckpointCorruptError, CheckpointEnvelope,
                                HealthCheckpointStore, records_to_entries)
from core.sq_episode_policy import mirror_ttl_s
from core.sq_epoch import EpochOwner
from core.sq_flush import clamp_checkpoint_saved_at, reconcile_and_save
from core.sq_health_owner import PairHealthOwner
from core.sq_mirror_fsm import record_expiry
from core.sq_storage import BUNDLE_SUFFIX, StorageBinding
from core.sq_storage_worker import BundleWriter, StorageWorker
from core.sq_types import ConfigSnapshot, Effect, EffectKind

logger = logging.getLogger(__name__)

class RuntimeEffects:
    """Persist already-applied owner transitions and their cache projections."""

    def __init__(
        self, owner: PairHealthOwner, epoch_owner: EpochOwner, checkpoint: HealthCheckpointStore,
        projector: CoalescingCacheProjector, mirror: LockedCacheMirror, checkpoint_path: str | Path,
        config: ConfigSnapshot, *, bundle_store: HealthBundleStore | None = None,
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
        self._needs_reconcile = False
        self._owner_fence_epoch: int | None = None
        self._lock = RLock()
        self._stop_fenced = False
        self._bundle: BundleWriter | None = None
        self._bind_bundle(bundle_store)
        self.last_successful_flush_at_s: float | None = None
        self.last_error: str | None = None
        self.update_config(config)

    @property
    def storage_worker(self) -> StorageWorker[BundleState] | None:
        bundle = self._bundle
        return bundle.worker if bundle is not None else None

    @property
    def commit_unknown(self) -> bool:
        worker = self.storage_worker
        return worker is not None and worker.commit_unknown

    def _bind_bundle(self, store: HealthBundleStore | None, *, binding_token: object | None = None,
                     is_owner_active: Callable[[], bool] | None = None) -> None:
        if self._stop_fenced:
            raise RuntimeError("sq_storage_stop_fenced")
        self._bundle = rebind_bundle(self._bundle, store, binding_token=binding_token, is_owner_active=is_owner_active)

    def begin_stop_fence(self) -> BundleWriter | None:
        with self._lock:
            if self._bundle is not None:
                self._bundle.worker.revoke_binding()
            self._stop_fenced = True
            return self._bundle

    def end_stop_fence(self) -> None:
        with self._lock:
            self._stop_fenced = False

    def bind_storage(self, binding: StorageBinding) -> None:
        """Swap persistence and publication targets under the effects lock."""
        self.bind_storage_fenced(binding)

    def bind_storage_fenced(
        self, binding: StorageBinding, *, binding_token: object | None = None,
        is_owner_active: Callable[[], bool] | None = None,
    ) -> None:
        """Like bind_storage(), but tie the bundle writer to a binding token and owner guard."""
        with self._lock:
            if self._stop_fenced:
                raise RuntimeError("sq_storage_stop_fenced")
            self._bind_bundle(binding.bundle_store, binding_token=binding_token, is_owner_active=is_owner_active)
            self.mirror = binding.mirror
            self.checkpoint_path = binding.checkpoint_path
            self.checkpoint = binding.checkpoint
            self.update_config(self.config)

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
        saved_at = clamp_checkpoint_saved_at(now_s, records)
        self._pending_checkpoint = CheckpointEnvelope(stamp.boot_id, stamp.epoch, saved_at, records_to_entries(records))

    def _enqueue_mirror_effect(self, effect: Effect) -> None:
        if effect.kind not in (EffectKind.MIRROR_CACHE_SET, EffectKind.MIRROR_CACHE_CLEAR):
            return
        self._force_pending = True
        record = self.owner.snapshot(effect.pair) if effect.pair is not None else None
        if record is None:
            return
        stamp = self.epoch_owner.current()
        if effect.kind is EffectKind.MIRROR_CACHE_SET:
            expires_at = effect.at_s + max(effect.ttl_s, mirror_ttl_s(record.quarantine_until_s, effect.at_s, self.config))
            accepted = self.projector.enqueue_set(record.pair, expires_at, stamp.boot_id, stamp.epoch, record.version)
        else:
            accepted = self.projector.enqueue_clear(record.pair, stamp.boot_id, stamp.epoch, record.version)
        if not accepted:
            self.last_error = "projection_enqueue_rejected"
            raise CacheLockError(self.last_error)

    def apply(self, effects: tuple[Effect, ...], now_s: float) -> bool:
        """Capture updated owner state; quarantine/recovery force a durable flush."""
        with self._lock:
            durable = any(e.kind in (EffectKind.PERSIST_CHECKPOINT, EffectKind.MIRROR_CACHE_SET,
                                     EffectKind.MIRROR_CACHE_CLEAR) for e in effects)
            if durable:
                self._capture(now_s)
            for effect in effects:
                self._enqueue_mirror_effect(effect)
            return self.flush(now_s)

    def reproject(self, now_s: float, *, owner_fence_epoch: int | None = None) -> bool:
        """Persist reconciled startup state before publishing sets and LIVE clears."""
        with self._lock:
            self._owner_fence_epoch = owner_fence_epoch
            self._capture(now_s)
            self._force_pending = True
            try:
                self.projector.reproject(self.owner.snapshots(), self.epoch_owner.current(), now_s=now_s, config=self.config)
            except Exception:
                self.last_error = "projection_enqueue_failed"
                raise
            return self.flush(now_s, force=True)

    def flush(self, now_s: float, *, force: bool = False) -> bool:
        """Retry pending work; return False for deferred, stale, or unreconciled saves."""
        if not math.isfinite(now_s):
            raise ValueError("now_s must be finite")
        with self._lock:
            if self._bundle is not None:
                return self._flush_bundle(self._bundle, now_s)
            if self.checkpoint_path.name.endswith(BUNDLE_SUFFIX):
                raise RuntimeError("SQ bundle storage must be bound before writing a v2 path")
            if self._needs_reconcile and (
                self._owner_fence_epoch is not None or not reconcile_and_save(self, now_s)
            ):
                return False
            if not self._save_pending(now_s, force):
                return False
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

    def _flush_bundle(self, bundle: BundleWriter, now_s: float) -> bool:
        pending = self._pending_checkpoint
        if (pending is not None and self._owner_fence_epoch is not None
                and pending.epoch > self._owner_fence_epoch):
            # Bundle successor checks only compare boot IDs within the same epoch.
            self.last_error = "bundle_owner_fence_unverified"
            return False
        deltas = self.projector.drain(self.config.max_pairs)
        offered: OfferResult | None = None
        try:
            if pending is None and deltas:
                self._capture(now_s)
                pending = self._pending_checkpoint
            if pending is not None:
                offered = bundle.offer(pending, deltas, now_s, self.config.max_pairs)
        finally:
            if offered is not OfferResult.ACCEPTED:
                for delta in deltas:
                    self.projector.enqueue_delta(delta)
        if offered is OfferResult.ACCEPTED:
            self._pending_checkpoint = None
            self._force_pending = False
        elif offered is not None:
            if offered is OfferResult.REJECTED:
                self.last_error = "bundle_storage_revoked"
            return False
        status = bundle.worker.status
        self.last_successful_flush_at_s = status.last_successful_flush_at_s
        self.last_error = bundle_status_error(status)
        return not status.commit_unknown and status.oldest_unacked_at_s is None

    def _save_checkpoint(self, pending: CheckpointEnvelope) -> bool:
        if self._owner_fence_epoch is None:
            return self.checkpoint.save(pending)
        return self.checkpoint.save_if_owner(
            pending, expected_boot_id=pending.boot_id, min_foreign_epoch=self._owner_fence_epoch,
        )

    def _save_pending(self, now_s: float, force: bool) -> bool:
        """A fenced stop never recovers ownership or publishes after a failed save."""
        pending = self._pending_checkpoint
        if pending is None:
            return True
        last = self.last_successful_flush_at_s
        if (not force and not self._force_pending and last is not None
                and now_s - last < self.config.checkpoint_flush_interval_s):
            return False
        try:
            self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            if not self._save_checkpoint(pending):
                logger.warning("sq_checkpoint_save_rejected pairs=%d", len(pending.records))
                self.last_error = "checkpoint_save_rejected"
                self._needs_reconcile = self._owner_fence_epoch is None
                if self._owner_fence_epoch is None:
                    self._pending_checkpoint = None
                self._force_pending = True
                return False
        except CheckpointCorruptError:
            # Unfenced recovery can still publish clears after recapturing corrupt state.
            logger.warning("sq_checkpoint_corrupt_recaptured", exc_info=True)
            self.last_error = "checkpoint_save_corrupt_recaptured"
            if self._owner_fence_epoch is not None:
                return False
            self._capture(now_s)
            self._force_pending = True
        except Exception:
            self.last_error = "checkpoint_save_failed"
            raise
        else:
            self.last_successful_flush_at_s = now_s
            self._pending_checkpoint = None
            self._force_pending = False
        return True

    def _confirms(self, deltas: tuple[CacheProjectionDelta, ...], now_s: float) -> bool:
        """Recognize retries after publication succeeded but its caller saw failure."""
        active = self.mirror.read_active(now_s)
        for delta in deltas:
            record = active.get(delta.cache_key)
            if record is not None and not is_owned_record(record) and record_expiry(record) > now_s:
                continue
            if delta.action == "clear" or delta.expires_at_s <= now_s:
                if record is not None:
                    return False
            elif record is None or any(record.get(f) != v for f, v in (
                ("mirror_boot_id", delta.boot_id), ("mirror_epoch", delta.epoch),
                ("mirror_version", delta.pair_version), ("expires_at", delta.expires_at_s), ("reason", delta.reason),
            )):
                return False
        return True
