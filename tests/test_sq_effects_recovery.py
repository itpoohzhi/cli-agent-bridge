"""SQ-PERSIST-001: a rejected checkpoint save must reconcile, not clog `flush()` forever."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sq_test_support import sq_isolation as sq_isolation

from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_checkpoint import CheckpointEnvelope, HealthCheckpointStore, records_to_entries
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_reconcile import reconcile_checkpoint
from core.sq_runtime_effects import RuntimeEffects
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, Effect, EffectKind, HealthState, PairKey

pytestmark = pytest.mark.usefixtures("sq_isolation")

CONFIG = ConfigSnapshot(enabled=True)
PAIR_P = PairKey("model-p", "route")
PAIR_Q = PairKey("model-q", "route")


def _runtime_effects(tmp_path: Path, *, epoch: int, boot_id: str) -> RuntimeEffects:
    owner = PairHealthOwner(CONFIG, epoch=epoch)
    epoch_owner = EpochOwner(boot_id=boot_id, initial_epoch=epoch)
    checkpoint_path = tmp_path / "checkpoint.json"
    checkpoint = HealthCheckpointStore(checkpoint_path, config=CONFIG)
    projector = CoalescingCacheProjector(CONFIG.max_pairs)
    mirror = LockedCacheMirror(tmp_path / "quota.json", CONFIG.max_pairs)
    return RuntimeEffects(owner, epoch_owner, checkpoint, projector, mirror, checkpoint_path, CONFIG)


def _seed(effects: RuntimeEffects, record: PairHealthRecord) -> None:
    effects.owner._records[record.pair] = record  # type: ignore[attr-defined]


def test_rejected_save_blocks_mirror_then_next_flush_reconciles_and_publishes(
    tmp_path: Path,
) -> None:
    """First flush() after a foreign epoch=245 rejects, needs_reconcile=True; next flush reconciles."""
    foreign = CheckpointEnvelope(
        "foreign-boot", 245, 500.0,
        records_to_entries((
            PairHealthRecord(
                PAIR_P, state=HealthState.QUARANTINED, version=3, quarantine_until_s=900.0, epoch=245,
            ),
        )),
    )
    checkpoint_path = tmp_path / "checkpoint.json"
    assert HealthCheckpointStore(checkpoint_path, config=CONFIG).save(foreign) is True

    effects = _runtime_effects(tmp_path, epoch=244, boot_id="local-boot")
    local_p = PairHealthRecord(
        PAIR_P, state=HealthState.QUARANTINED, version=5, quarantine_until_s=950.0, epoch=244,
    )
    local_q = PairHealthRecord(PAIR_Q, state=HealthState.LIVE, version=1, epoch=244)
    _seed(effects, local_p)
    _seed(effects, local_q)
    effects._capture(600.0)
    stamp = effects.epoch_owner.current()
    assert effects.projector.enqueue_set(PAIR_P, 950.0, stamp.boot_id, stamp.epoch, 5) is True

    assert effects.flush(600.0) is False
    assert effects.last_error == "checkpoint_save_rejected"
    assert effects._needs_reconcile is True  # type: ignore[attr-defined]
    assert "model-p@route" not in effects.mirror.read_active(600.0)

    assert effects.flush(600.0) is True
    assert effects._needs_reconcile is False  # type: ignore[attr-defined]
    assert effects.epoch_owner.epoch == 246
    published = effects.mirror.read_active(600.0)
    assert "model-p@route" in published

    stored = {r.pair: r for r in effects.owner.snapshots()}
    assert stored[PAIR_P].version == 5  # local record outranks disk's version=3
    assert PAIR_Q in stored  # local-only record survives the merge
    assert stored[PAIR_P].epoch == 246


def test_mutations_after_rejection_are_not_lost(tmp_path: Path) -> None:
    """An in-memory mutation made after the rejection must still win at the retry."""
    foreign = CheckpointEnvelope(
        "foreign-boot", 10, 5.0, records_to_entries((PairHealthRecord(PAIR_P, version=1, epoch=10),)),
    )
    checkpoint_path = tmp_path / "checkpoint.json"
    assert HealthCheckpointStore(checkpoint_path, config=CONFIG).save(foreign) is True

    effects = _runtime_effects(tmp_path, epoch=9, boot_id="local-boot")
    _seed(effects, PairHealthRecord(PAIR_P, version=1, epoch=9))
    effects._capture(100.0)
    assert effects.flush(100.0) is False
    assert effects._needs_reconcile is True  # type: ignore[attr-defined]

    # A fresh traffic event mutates owner state before the retry runs.
    _seed(effects, PairHealthRecord(PAIR_P, version=7, last_detail="post-rejection"))

    assert effects.flush(100.0) is True
    stored = {r.pair: r for r in effects.owner.snapshots()}
    assert stored[PAIR_P].version == 7
    assert stored[PAIR_P].last_detail == "post-rejection"


def test_merge_disk_newer_record_wins() -> None:
    local = (PairHealthRecord(PAIR_P, version=1, quarantine_until_s=1.0),)
    disk = CheckpointEnvelope(
        "boot", 5, 10.0,
        records_to_entries((PairHealthRecord(PAIR_P, version=4, quarantine_until_s=4.0),)),
    )
    result = reconcile_checkpoint(local_records=local, local_epoch=5, local_boot_id="boot", disk=disk, config=CONFIG)
    assert (result.records[0].version, result.records[0].quarantine_until_s) == (4, 4.0)


def test_merge_local_newer_record_wins() -> None:
    local = (PairHealthRecord(PAIR_P, version=9, quarantine_until_s=9.0),)
    disk = CheckpointEnvelope(
        "boot", 5, 10.0, records_to_entries((PairHealthRecord(PAIR_P, version=2, quarantine_until_s=2.0),)),
    )
    result = reconcile_checkpoint(local_records=local, local_epoch=5, local_boot_id="boot", disk=disk, config=CONFIG)
    assert (result.records[0].version, result.records[0].quarantine_until_s) == (9, 9.0)


def test_merge_disjoint_pairs_keeps_both() -> None:
    local = (PairHealthRecord(PAIR_P, version=1),)
    disk = CheckpointEnvelope("boot", 5, 10.0, records_to_entries((PairHealthRecord(PAIR_Q, version=1),)))
    result = reconcile_checkpoint(local_records=local, local_epoch=5, local_boot_id="boot", disk=disk, config=CONFIG)
    assert {r.pair for r in result.records} == {PAIR_P, PAIR_Q}


def test_merge_equal_version_conflict_prefers_disk_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    local = (PairHealthRecord(PAIR_P, version=3, quarantine_until_s=11.0),)
    disk = CheckpointEnvelope(
        "boot", 5, 10.0,
        records_to_entries((PairHealthRecord(PAIR_P, version=3, quarantine_until_s=22.0),)),
    )
    with caplog.at_level("WARNING"):
        result = reconcile_checkpoint(
            local_records=local, local_epoch=5, local_boot_id="boot", disk=disk, config=CONFIG,
        )
    assert result.records[0].quarantine_until_s == 22.0
    assert any("reconcile_conflict" in record.message for record in caplog.records)


def test_reconcile_clamps_saved_at_for_foreign_future_quarantine_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    """reconcile_and_save clamps saved_at >= foreign quarantine_started_at_s rather than failing corrupt."""
    foreign_record = PairHealthRecord(
        PAIR_P, state=HealthState.QUARANTINED, version=3,
        quarantine_started_at_s=950.0, quarantine_until_s=1200.0, epoch=245,
    )
    foreign = CheckpointEnvelope("foreign-boot", 245, 960.0, records_to_entries((foreign_record,)))
    checkpoint_path = tmp_path / "checkpoint.json"
    assert HealthCheckpointStore(checkpoint_path, config=CONFIG).save(foreign) is True

    effects = _runtime_effects(tmp_path, epoch=244, boot_id="local-boot")
    effects.owner.restore_records((PairHealthRecord(PAIR_P, state=HealthState.LIVE, version=1, epoch=244),))
    assert effects.apply((Effect(EffectKind.PERSIST_CHECKPOINT, PAIR_P, 600.0),), 600.0) is False
    assert effects.last_error == "checkpoint_save_rejected"

    with caplog.at_level("WARNING"):
        assert effects.flush(600.0) is True
    assert not any("sq_reconcile_save_corrupt" in r.message for r in caplog.records)
    assert effects.last_error is None
    saved = effects.checkpoint.load(600.0)
    assert saved is not None
    assert saved.saved_at_s >= 950.0
    assert saved.records[0].quarantine_started_at_s == 950.0


def test_equal_version_epoch_change_is_not_a_conflict(caplog: pytest.LogCaptureFixture) -> None:
    local = PairHealthRecord(PAIR_P, version=3, epoch=9)
    disk = CheckpointEnvelope("foreign", 10, 10.0, records_to_entries((replace(local, epoch=10),)))
    with caplog.at_level("WARNING"):
        result = reconcile_checkpoint(local_records=(local,), local_epoch=9,
                                      local_boot_id="local", disk=disk, config=CONFIG)
    assert len(result.records) == 1
    assert not any("reconcile_conflict" in r.message for r in caplog.records)


@pytest.mark.parametrize("state", [HealthState.QUARANTINED, HealthState.PROBING, HealthState.LIVE])
def test_capacity_conflict_preserves_disk_and_blocks_publication(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, state: HealthState,
) -> None:
    config = replace(CONFIG, max_pairs=1)
    local = PairHealthRecord(PAIR_P, state=HealthState.LIVE, version=100, epoch=9)
    disk_record = PairHealthRecord(PAIR_Q, state=state, version=1, epoch=10)
    disk = CheckpointEnvelope("foreign", 10, 10.0, records_to_entries((disk_record,)))
    result = reconcile_checkpoint(local_records=(local,), local_epoch=9,
                                  local_boot_id="local", disk=disk, config=config)
    assert result.capacity_conflict
    assert {r.pair for r in result.records} == {PAIR_P, PAIR_Q}
    effects = _runtime_effects(tmp_path, epoch=9, boot_id="local")
    effects.update_config(config)
    effects.checkpoint = HealthCheckpointStore(effects.checkpoint_path, config=config)
    effects.owner.restore_records((local,))
    assert effects.checkpoint.save(disk)
    before = effects.checkpoint_path.read_bytes()
    effects._capture(10.0)
    assert effects.projector.enqueue_set(PAIR_P, 100.0, "local", 9, 100)
    assert not effects.flush(10.0)
    with caplog.at_level("WARNING"):
        assert not effects.flush(10.0)
    assert effects.last_error == "reconcile_capacity_conflict"
    assert any("sq_reconcile_capacity_conflict" in r.message for r in caplog.records)
    assert effects.checkpoint_path.read_bytes() == before
    assert effects.checkpoint.load(10.0) == disk
    assert effects.mirror.read_active(10.0) == {}


def test_local_bump_during_recovery_save_defers_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    effects = _runtime_effects(tmp_path, epoch=9, boot_id="local")
    local = PairHealthRecord(PAIR_P, version=2, epoch=9)
    disk = CheckpointEnvelope("foreign", 10, 10.0,
                              records_to_entries((replace(local, epoch=10),)))
    effects.owner.restore_records((local,))
    assert effects.checkpoint.save(disk)
    effects._capture(10.0)
    assert not effects.flush(10.0)
    save = effects.checkpoint.save

    def save_then_bump(candidate: CheckpointEnvelope) -> bool:
        accepted = save(candidate)
        while effects.epoch_owner.epoch <= candidate.epoch:
            effects.epoch_owner.bump("concurrent")
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(effects.checkpoint, "save", save_then_bump)
        assert not effects.flush(10.0)
    assert effects.last_error == "reconcile_epoch_advanced"
    assert effects._needs_reconcile
    assert effects.owner.snapshot(PAIR_P) == local
    assert effects.mirror.read_active(10.0) == {}
    assert effects.flush(10.0)
