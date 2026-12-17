"""Detect a foreign blue/green writer so a draining process never overwrites it.

Compare against the pre-stop epoch when a local stop bump has already fenced
completions. This read-only check avoids unnecessary work; the store must
still validate ownership under its write lock before persisting stop state.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.sq_checkpoint import CheckpointCorruptError, HealthCheckpointStore
from core.sq_epoch import EpochOwner


@dataclass(frozen=True, slots=True)
class WriterLeaseStatus:
    """Read-only verdict on whether disk already belongs to another process."""

    foreign_owner: bool
    disk_epoch: int | None
    disk_boot_id: str | None


def check_writer_lease(
    checkpoint: HealthCheckpointStore, epoch_owner: EpochOwner, now_s: float,
    *, min_foreign_epoch: int | None = None,
) -> WriterLeaseStatus:
    """Compare disk epoch/boot_id against the local stamp without mutating either."""
    try:
        saved = checkpoint.load(now_s)
    except CheckpointCorruptError:
        return WriterLeaseStatus(False, None, None)
    if saved is None:
        return WriterLeaseStatus(False, None, None)
    stamp = epoch_owner.current()
    threshold = stamp.epoch if min_foreign_epoch is None else min_foreign_epoch
    foreign = saved.epoch >= threshold and saved.boot_id != stamp.boot_id
    return WriterLeaseStatus(foreign, saved.epoch, saved.boot_id)
