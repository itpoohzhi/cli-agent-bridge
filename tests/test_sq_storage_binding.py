"""SQ-PERSIST-001: mirror and checkpoint must never bind to two different paths."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from sq_test_support import sq_isolation as sq_isolation

from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import CheckpointEnvelope, records_to_entries
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_transition import PairHealthRecord
from core.sq_types import PairKey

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
