"""Replay a rejected SQ checkpoint save by reconciling local and disk state once.

Called from ``RuntimeEffects.flush()`` while its state lock is already held.
Operates directly on the effects instance's internal fields by design: this
module *is* the recovery half of that flush contract, split out only to keep
``core/sq_runtime_effects.py`` under its line budget.
"""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_checkpoint import (
    CheckpointCorruptError, CheckpointEnvelope, HealthCheckpointStore, records_to_entries,
)
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_reconcile import ReconciledCheckpoint, reconcile_checkpoint
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot

logger = logging.getLogger(__name__)


class EffectsHost(Protocol):
    """The subset of `RuntimeEffects` this module reads/mutates; avoids an import cycle."""

    owner: PairHealthOwner
    epoch_owner: EpochOwner
    checkpoint: HealthCheckpointStore
    checkpoint_path: Path
    projector: CoalescingCacheProjector
    config: ConfigSnapshot
    last_successful_flush_at_s: float | None
    last_error: str | None
    _needs_reconcile: bool
    _pending_checkpoint: CheckpointEnvelope | None
    _force_pending: bool


def clamp_checkpoint_saved_at(now_s: float, records: tuple[PairHealthRecord, ...]) -> float:
    """Clamp saved_at_s to be at least now_s, every sample time, and every quarantine start."""
    return max(
        (
            now_s,
            *(s.at_s for r in records for s in r.samples),
            *(r.quarantine_started_at_s for r in records if r.quarantine_started_at_s is not None),
        )
    )


def reconcile_and_save(effects: EffectsHost, now_s: float) -> bool:
    """Merge disk + in-memory records, persist them, then republish owner state."""
    stamp = effects.epoch_owner.current()
    try:
        disk = effects.checkpoint.load(now_s)
    except CheckpointCorruptError:
        logger.warning("sq_reconcile_disk_corrupt", exc_info=True)
        disk = None
    reconciled = reconcile_checkpoint(
        local_records=effects.owner.snapshots(), local_epoch=stamp.epoch,
        local_boot_id=stamp.boot_id, disk=disk, config=effects.config,
    )
    if reconciled.capacity_conflict:
        logger.warning("sq_reconcile_capacity_conflict total=%d max_pairs=%d",
                       len(reconciled.records), effects.config.max_pairs)
        effects.last_error = "reconcile_capacity_conflict"
        return False
    return _persist_reconciled(effects, now_s, reconciled)


def _persist_reconciled(effects: EffectsHost, now_s: float, reconciled: ReconciledCheckpoint) -> bool:
    """Publish recovery only if the local epoch still accepts the saved generation."""
    # Every persisted record's own epoch must agree with the envelope epoch (codec invariant),
    # even though the merge may have adopted records minted under a lower local/disk epoch.
    normalized = tuple(replace(r, epoch=reconciled.epoch) for r in reconciled.records)
    saved_at = clamp_checkpoint_saved_at(now_s, normalized)
    candidate = CheckpointEnvelope(
        reconciled.boot_id, reconciled.epoch, saved_at, records_to_entries(normalized),
    )
    try:
        effects.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        if not effects.checkpoint.save(candidate):
            logger.warning("sq_reconcile_save_rejected epoch=%d", reconciled.epoch)
            return False
    except CheckpointCorruptError:
        logger.warning("sq_reconcile_save_corrupt", exc_info=True)
        return False
    try:
        effects.epoch_owner.sync_epoch(reconciled.epoch)
    except ValueError:
        effects._needs_reconcile = True
        effects.last_error = "reconcile_epoch_advanced"
        return False
    effects.owner.restore_records(normalized)
    effects.owner.update_config(effects.config, reconciled.epoch, now_s)
    effects.projector.freeze(reconciled.epoch)
    effects.projector.reproject(
        effects.owner.snapshots(), effects.epoch_owner.current(), now_s=now_s, config=effects.config,
    )
    effects._needs_reconcile = False
    effects._pending_checkpoint = None
    effects._force_pending = False
    effects.last_successful_flush_at_s = now_s
    effects.last_error = None
    return True
