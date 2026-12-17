"""Pure merge of local and on-disk SQ checkpoint state after a rejected save.

A rejected ``HealthCheckpointStore.save()`` means a foreign process already
advanced the on-disk epoch/boot_id, or a sibling pair version moved ahead
under us. This module never mutates records in place and never sums/merges
individual fields or samples: per pair, the record with the strictly higher
``version`` wins outright; a tie is resolved in favour of the disk record
(it already survived the store's own staleness check).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from core.sq_checkpoint import CheckpointEnvelope, entries_to_records
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, PairKey

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReconciledCheckpoint:
    """Consolidated epoch/boot_id/records ready to persist and restore."""

    epoch: int
    boot_id: str
    records: tuple[PairHealthRecord, ...]


def _cap(records: tuple[PairHealthRecord, ...], config: ConfigSnapshot) -> tuple[PairHealthRecord, ...]:
    """Keep the highest-version records when merge exceeds capacity."""
    if len(records) <= config.max_pairs:
        return records
    keep = {r.pair for r in sorted(records, key=lambda r: r.version, reverse=True)[: config.max_pairs]}
    return tuple(r for r in records if r.pair in keep)


def _merge_records(
    local_records: tuple[PairHealthRecord, ...],
    disk_records: tuple[PairHealthRecord, ...],
) -> tuple[PairHealthRecord, ...]:
    """Merge whole records by pair, never blending fields of two versions."""
    merged: dict[PairKey, PairHealthRecord] = {}
    order: list[PairKey] = []
    for record in local_records:
        merged[record.pair] = record
        order.append(record.pair)
    for drec in disk_records:
        lrec = merged.get(drec.pair)
        if lrec is None:
            merged[drec.pair] = drec
            order.append(drec.pair)
        elif drec.version > lrec.version:
            merged[drec.pair] = drec
        elif drec.version == lrec.version and drec != lrec:
            logger.warning("sq_checkpoint_reconcile_conflict pair=%r version=%d", drec.pair, drec.version)
            merged[drec.pair] = drec
    return tuple(merged[pair] for pair in order)


def reconcile_checkpoint(
    *,
    local_records: tuple[PairHealthRecord, ...],
    local_epoch: int,
    local_boot_id: str,
    disk: CheckpointEnvelope | None,
    config: ConfigSnapshot,
) -> ReconciledCheckpoint:
    """Resolve the epoch/boot_id/records a rejected save must retry with."""
    if disk is None:
        return ReconciledCheckpoint(local_epoch, local_boot_id, _cap(local_records, config))
    foreign = disk.epoch > local_epoch or (disk.epoch == local_epoch and disk.boot_id != local_boot_id)
    epoch = max(local_epoch, disk.epoch) + 1 if foreign else local_epoch
    merged = _merge_records(local_records, entries_to_records(disk.records))
    return ReconciledCheckpoint(epoch, local_boot_id, _cap(merged, config))
