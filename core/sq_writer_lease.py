"""Detect a foreign blue/green writer so a draining process never overwrites it.

On ownership handoff, the new process has already raised the on-disk epoch
(``saved.epoch >= stamp.epoch and saved.boot_id != stamp.boot_id``, including
the equal-epoch ``E == E`` case between ``_fence()`` and ``_finish()``).
This read-only check tells the old process to skip ``bump()``/``reproject()``
instead of clobbering the sibling's state.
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
) -> WriterLeaseStatus:
    """Compare disk epoch/boot_id against the local stamp without mutating either."""
    try:
        saved = checkpoint.load(now_s)
    except CheckpointCorruptError:
        return WriterLeaseStatus(False, None, None)
    if saved is None:
        return WriterLeaseStatus(False, None, None)
    stamp = epoch_owner.current()
    foreign = saved.epoch >= stamp.epoch and saved.boot_id != stamp.boot_id
    return WriterLeaseStatus(foreign, saved.epoch, saved.boot_id)
