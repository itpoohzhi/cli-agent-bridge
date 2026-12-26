"""Detached bundle lifecycle: cold restore/commit I/O and fenced writer replacement.

Leaf helper: it must not import composition, runtime lifecycle or effects. Callers run
load_bundle_state() and commit_bundle_plan() without holding runtime or effects locks.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from core.sq_bundle_receipt import make_token
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_cache_lock import CacheLockError
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEnvelope
from core.sq_mirror_fsm import MirrorSnapshot, apply_mirror_batch
from core.sq_storage_recovery import RecoveryConfig
from core.sq_storage_worker import BundleWriter, StorageStatus

__all__ = [
    "BundleNotCommittedError",
    "BundleRestorePlan",
    "bundle_status_error",
    "commit_bundle_plan",
    "load_bundle_state",
    "make_bundle_writer",
    "prepare_bundle_commit",
    "rebind_bundle",
    "retire_bundle_for_rebind",
]


class BundleNotCommittedError(BundleCommitError):
    """The store returned a non-committed status instead of raising."""

    def __init__(self, status: CommitStatus) -> None:
        Exception.__init__(self, f"SQ bundle commit failed: {status.name}")
        self.status = status
        self.receipt = None


@dataclass(frozen=True, slots=True)
class BundleRestorePlan:
    """One prepared cold commit; the writer stays untouched until it is durable."""

    bundle: BundleWriter
    state: BundleState | None
    target_seq: int
    target_state: BundleState
    projection: MirrorSnapshot


def load_bundle_state(bundle: BundleWriter | None, now_s: float) -> BundleState | None:
    """Read the stored bundle; cold I/O, so never call it under a runtime lock."""
    return None if bundle is None else bundle.store.load(now_s=now_s)


def _baseline(bundle: BundleWriter, state: BundleState | None) -> tuple[int, MirrorSnapshot]:
    """Pick the newest known projection: the stored one unless the writer is ahead of it."""
    known_seq = max(bundle._seq, bundle.worker.acked_seq)
    match state:
        # Positional order is the BundleState constructor order used by BundleWriter.
        case BundleState(_, _, _, _, seq, _, owned, tombstones, fence_epoch) if seq >= known_seq:
            return seq, replace(
                bundle._projection, owned=owned, tombstones=tombstones, fence_epoch=fence_epoch or None,
            )
        case _:
            return known_seq, bundle._projection


def prepare_bundle_commit(
    bundle: BundleWriter,
    state: BundleState | None,
    envelope: CheckpointEnvelope,
    deltas: tuple[CacheProjectionDelta, ...],
    now_s: float,
    max_pairs: int,
) -> BundleRestorePlan:
    """Compose the next bundle on top of the stored state without I/O or mutation."""
    base_seq, base = _baseline(bundle, state)
    projection, result = apply_mirror_batch(base, deltas, now_s, max_pairs)
    if result.rejected:
        raise CacheLockError("SQ cache projection rejected")
    target_seq = base_seq + 1
    target_state = BundleState(
        bundle.profile, bundle.colour, envelope.epoch, envelope.boot_id, target_seq, envelope,
        projection.owned, projection.tombstones, projection.fence_epoch or 0,
    )
    return BundleRestorePlan(bundle, state, target_seq, target_state, projection)


def commit_bundle_plan(plan: BundleRestorePlan, *, adopt_projection: bool = True) -> None:
    """Write the plan and optionally advance its writer after a confirmed commit.

    Detached callers adopt the projection under their own lock after this returns.
    Raises BundleCommitError if the bundle was not committed.
    """
    bundle = plan.bundle
    bundle.store.path.parent.mkdir(parents=True, exist_ok=True)
    status = bundle.store.save_atomic(plan.target_state)
    if status is not CommitStatus.COMMITTED:
        raise BundleNotCommittedError(status)
    if adopt_projection:
        bundle._seq = plan.target_seq
        bundle._projection = plan.projection


def retire_bundle_for_rebind(
    current: BundleWriter | None, store: HealthBundleStore | None,
) -> tuple[bool, str | None]:
    """Return (reuse current writer, reason why a present writer was retired).

    Only a live writer of the same store instance is reused. Any other writer must
    retire cleanly, which fences it before its replacement can be created.
    """
    if current is None:
        return False, None
    worker = current.worker
    if store is not None and current.store is store and not worker.is_revoked:
        return True, None
    if not worker.try_retire_if_clean():
        # A clean runtime stop may already have revoked the writer.
        with worker._lock:
            if not (
                worker.is_revoked
                and worker._pending is None
                and worker._unknown_seq is None
                and worker._idle.is_set()
            ):
                raise RuntimeError("SQ bundle storage has unacknowledged or active writes")
    worker.stop(0.0)
    return False, "unbound" if store is None else "store_replaced"


def make_bundle_writer(
    store: HealthBundleStore,
    *,
    binding_token: object | None = None,
    recovery_config: RecoveryConfig | None = None,
    is_owner_active: Callable[[], bool] | None = None,
) -> BundleWriter:
    """Create a writer with an authoritative local token, fresh unless supplied."""
    return BundleWriter(
        store,
        binding_token=make_token() if binding_token is None else binding_token,
        recovery_config=recovery_config,
        is_owner_active=is_owner_active,
    )


def rebind_bundle(
    current: BundleWriter | None,
    store: HealthBundleStore | None,
    *,
    binding_token: object | None = None,
    is_owner_active: Callable[[], bool] | None = None,
) -> BundleWriter | None:
    """Reuse the current writer or replace it after a clean retire; no bundle file I/O."""
    # A new token or owner guard cannot be applied to a live writer, so it forces a retire.
    refence = current is not None and (
        (binding_token is not None and current.worker.binding_token is not binding_token)
        or (is_owner_active is not None and getattr(current.worker, "owner_active_guard", None) is not is_owner_active)
    )
    reused, _ = retire_bundle_for_rebind(current, None if refence else store)
    if reused:
        return current
    if store is None:
        return None
    writer = make_bundle_writer(store, binding_token=binding_token, is_owner_active=is_owner_active)
    if current is not None and current.store.path == store.path:
        # Same file: restarting at seq 0 with an empty projection would look like a stale write.
        writer._seq = max(current._seq, current.worker.acked_seq)
        writer._projection = current._projection
    return writer


def bundle_status_error(status: StorageStatus) -> str | None:
    """Map a published worker status to the effects error code."""
    if status.commit_unknown:
        return "bundle_commit_unknown"
    return "bundle_save_failed" if status.consecutive_write_failures else None
