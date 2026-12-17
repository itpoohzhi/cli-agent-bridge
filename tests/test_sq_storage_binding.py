"""SQ-PERSIST-001: mirror and checkpoint must never bind to two different paths."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from sq_test_support import sq_isolation as sq_isolation

from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import CheckpointEnvelope, HealthCheckpointStore, records_to_entries
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_epoch import EpochStamp
from core.sq_transition import PairHealthRecord
from core.sq_types import HealthState, PairKey

pytestmark = pytest.mark.usefixtures("sq_isolation")

PAIR = PairKey("model", "route")


class _PathlessMirror:
    """A test double with no `.cache_path`, mimicking a hand-rolled mock mirror."""

    def __init__(self, max_keys: int) -> None:
        self.max_keys = max_keys


def test_bind_storage_derives_checkpoint_path_from_the_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # sq_isolation always pins BRIDGE_SQ_CHECKPOINT_PATH; clear it to exercise the
    # mirror-derived fallback a production env without that override would hit.
    monkeypatch.delenv("BRIDGE_SQ_CHECKPOINT_PATH", raising=False)
    runtime = SlidingQuarantineRuntime()
    try:
        mirror_path = tmp_path / "prod-quota.json"
        runtime.bind_storage(LockedCacheMirror(mirror_path, runtime.mirror.max_keys))
        expected = Path(f"{mirror_path}.sq-checkpoint")
        assert runtime._checkpoint_path == expected  # type: ignore[attr-defined]
        assert runtime.effects.checkpoint_path == expected
        assert runtime.checkpoint is runtime.effects.checkpoint
        assert runtime.effects.mirror is runtime.mirror
        assert runtime.mirror.cache_path == mirror_path
    finally:
        runtime.stop()


def test_bind_storage_respects_env_checkpoint_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    override = tmp_path / "custom.sq-checkpoint.json"
    monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(override))
    runtime = SlidingQuarantineRuntime()
    try:
        runtime.bind_storage(LockedCacheMirror(tmp_path / "prod-quota.json", runtime.mirror.max_keys))
        assert runtime._checkpoint_path == override  # type: ignore[attr-defined]
        assert runtime.effects.checkpoint_path == override
    finally:
        runtime.stop()


def test_bind_storage_respects_explicit_constructor_checkpoint_path(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.sq-checkpoint.json"
    runtime = SlidingQuarantineRuntime(checkpoint_path=explicit)
    try:
        runtime.bind_storage(LockedCacheMirror(tmp_path / "prod-quota.json", runtime.mirror.max_keys))
        assert runtime._checkpoint_path == explicit  # type: ignore[attr-defined]
    finally:
        runtime.stop()


def test_bind_storage_tolerates_a_pathless_mock_mirror(tmp_path: Path) -> None:
    """A test double without a real `.cache_path` must fall back to the prior checkpoint path."""
    runtime = SlidingQuarantineRuntime(checkpoint_path=tmp_path / "checkpoint.json")
    try:
        before = runtime._checkpoint_path  # type: ignore[attr-defined]
        runtime.bind_storage(_PathlessMirror(runtime.mirror.max_keys), mirror_path=None)  # type: ignore[arg-type]
        assert runtime._checkpoint_path == before  # type: ignore[attr-defined]
    finally:
        runtime.stop()


def test_server_binds_storage_before_start_bridge_tracker_without_a_second_start() -> None:
    """`bind_storage` must precede `start_bridge_tracker`, with no later redundant `.start()`."""
    source = Path(__file__).resolve().parents[1].joinpath("server.py").read_text(encoding="utf-8")
    bind_at = source.index("sq_runtime.bind_storage(")
    tracker_at = source.index("start_bridge_tracker(_PENALTY_TRACKER, LIFECYCLE)")
    assert bind_at < tracker_at
    tail = source[tracker_at:]
    assert "sq_runtime.start()" not in tail
    assert "sq_runtime.mirror = " not in tail


def test_stop_does_not_clobber_disk_once_a_newer_foreign_boot_owns_it(tmp_path: Path) -> None:
    """A late stop()/_finish() must skip bump+reproject once disk already belongs to a sibling."""
    checkpoint_path = tmp_path / "checkpoint.json"
    runtime = SlidingQuarantineRuntime(cache_path=tmp_path / "quota.json", checkpoint_path=checkpoint_path)
    runtime._config = replace(runtime._config, enabled=True)  # type: ignore[attr-defined]
    runtime._restored = True  # type: ignore[attr-defined]
    local_epoch_before = runtime.epoch_owner.epoch

    foreign = CheckpointEnvelope(
        "sibling-boot", local_epoch_before, 10.0,
        records_to_entries((PairHealthRecord(PAIR, version=1, epoch=local_epoch_before),)),
    )
    assert runtime.checkpoint.save(foreign) is True
    before = checkpoint_path.read_bytes()

    assert runtime.lifecycle.stop(10.0) is True

    assert runtime.epoch_owner.epoch == local_epoch_before
    assert checkpoint_path.read_bytes() == before


@pytest.mark.parametrize("epoch_delta", [0, 1])
def test_finish_skips_foreign_owner_without_reconciling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, epoch_delta: int,
) -> None:
    runtime = SlidingQuarantineRuntime(cache_path=tmp_path / "quota.json",
                                       checkpoint_path=tmp_path / "checkpoint.json")
    runtime._config = replace(runtime._config, enabled=True)
    runtime._restored = True
    foreign = CheckpointEnvelope("foreign", runtime.epoch_owner.epoch + epoch_delta, 10.0, ())
    assert runtime.checkpoint.save(foreign)
    before = runtime.effects.checkpoint_path.read_bytes()

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("foreign owner must skip reconciliation and publication")

    monkeypatch.setattr(runtime.owner, "reconcile_expiries", forbidden)
    monkeypatch.setattr(runtime.effects, "reproject", forbidden)
    runtime.lifecycle._finish(10.0)
    assert runtime.effects.checkpoint_path.read_bytes() == before


def _stopping_runtime(tmp_path: Path) -> SlidingQuarantineRuntime:
    runtime = SlidingQuarantineRuntime(cache_path=tmp_path / "quota.json",
                                       checkpoint_path=tmp_path / "checkpoint.json")
    runtime._config = replace(runtime._config, enabled=True)
    runtime.effects.update_config(runtime._config)
    runtime._restored = True
    record = PairHealthRecord(PAIR, state=HealthState.QUARANTINED, version=1,
                              epoch=runtime.epoch_owner.epoch, quarantine_until_s=100.0)
    runtime.owner.restore_records((record,))
    assert runtime.checkpoint.save(CheckpointEnvelope(runtime.epoch_owner.boot_id,
        runtime.epoch_owner.epoch, 10.0, records_to_entries((record,))))
    runtime.epoch_owner.bump("local_transition_not_yet_flushed")
    runtime.owner.update_config(runtime._config, runtime.epoch_owner.epoch, 10.0)
    return runtime


@pytest.mark.parametrize("handoff_at", ["bump", "save"])
def test_stop_handoff_after_lease_check_preserves_foreign_bytes_and_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff_at: str,
) -> None:
    runtime = _stopping_runtime(tmp_path)
    epoch = runtime.epoch_owner.epoch
    foreign = CheckpointEnvelope("sibling-boot", epoch, 10.0, ())
    sibling = HealthCheckpointStore(runtime.effects.checkpoint_path, config=runtime._config)
    published: list[bytes] = []

    def handoff() -> None:
        assert sibling.save(foreign)
        published.append(runtime.effects.checkpoint_path.read_bytes())

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("stopping owner must never drain or publish over sibling")

    monkeypatch.setattr(runtime.projector, "drain", forbidden)
    monkeypatch.setattr(runtime.mirror, "apply_deltas", forbidden)
    _install_handoff(runtime, monkeypatch, handoff_at, handoff)
    assert runtime.lifecycle.stop(10.0)
    assert runtime.epoch_owner.epoch == epoch + 1
    assert len(published) == 1
    assert runtime.effects.checkpoint_path.read_bytes() == published[0]
    if handoff_at == "save":
        assert not runtime.effects.flush(10.0, force=True)
        assert not runtime.effects._needs_reconcile
    assert runtime.mirror.read_active(10.0) == {}


def _install_handoff(
    runtime: SlidingQuarantineRuntime, monkeypatch: pytest.MonkeyPatch,
    handoff_at: str, handoff: Callable[[], None],
) -> None:
    if handoff_at == "bump":
        bump = runtime.epoch_owner.bump

        def bump_after_handoff(reason: str = "") -> EpochStamp:
            handoff()
            return bump(reason)

        monkeypatch.setattr(runtime.epoch_owner, "bump", bump_after_handoff)
    else:
        save = runtime.checkpoint.save_if_owner

        def save_after_handoff(
            envelope: CheckpointEnvelope, *, expected_boot_id: str, min_foreign_epoch: int,
        ) -> bool:
            handoff()
            return save(envelope, expected_boot_id=expected_boot_id,
                        min_foreign_epoch=min_foreign_epoch)

        # Run the hook once; subsequent flushes must also refuse the foreign owner.
        def save_once(
            envelope: CheckpointEnvelope, *, expected_boot_id: str, min_foreign_epoch: int,
        ) -> bool:
            monkeypatch.setattr(runtime.checkpoint, "save_if_owner", save)
            return save_after_handoff(envelope, expected_boot_id=expected_boot_id,
                                      min_foreign_epoch=min_foreign_epoch)

        monkeypatch.setattr(runtime.checkpoint, "save_if_owner", save_once)
