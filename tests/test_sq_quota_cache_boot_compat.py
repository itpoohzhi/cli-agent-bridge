"""Regression tests for quota/SQ cache ownership during bridge startup."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import Literal, final, cast

import pytest

import core.sq_runtime_effects as runtime_effects_module
import core.sq_runtime_lifecycle as lifecycle_module
from core.sq_cache_lock import CacheLockError, LockedCacheMirror
from core.sq_cache_projection import CacheProjectionDelta, CoalescingCacheProjector
from core.sq_checkpoint import CheckpointEnvelope, HealthCheckpointStore
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_runtime_effects import RuntimeEffects
from core.sq_runtime_lifecycle import RuntimeHost, RuntimeLifecycle
from core.sq_scheduler import ProbeScheduler
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, PairKey
from server import QuotaCircuitBreakerCache

NOW = 1_750_000_000.0
KEY = "claude-haiku-5-5@opencode-go-claude"
PAIR = PairKey("claude-haiku-5-5", "opencode-go-claude")

def _delta(cache_key: str, action: Literal["set", "clear"], boot_id: str, epoch: int,
           version: int, expires_at_s: float, reason: str) -> CacheProjectionDelta:
    return CacheProjectionDelta(
        cache_key=cache_key,
        action=action,
        expires_at_s=expires_at_s,
        boot_id=boot_id,
        epoch=epoch,
        pair_version=version,
        reason=reason,
    )

@final
class _Owner:
    def __init__(self) -> None:
        self._records: tuple[PairHealthRecord, ...] = ()

    def snapshots(self) -> tuple[PairHealthRecord, ...]:
        return self._records

    def restore_records(self, records: tuple[PairHealthRecord, ...]) -> None:
        self._records = records

    def update_config(self, config: ConfigSnapshot, epoch: int, now_s: float) -> None:
        del config, epoch, now_s

    def reconcile_expiries(self, now_s: float, epoch: int) -> None:
        del now_s, epoch

@final
class _Checkpoint:
    def __init__(self, saved: CheckpointEnvelope | None) -> None:
        self.saved = saved

    def load(self, now_s: float) -> CheckpointEnvelope | None:
        del now_s
        return self.saved

    def save(self, envelope: CheckpointEnvelope) -> bool:
        self.saved = envelope
        return True

@final
class _Scheduler:
    def cancel_all(self) -> None:
        pass

    def cancel_transport(self, transport_id: str) -> None:
        del transport_id

@final
class _RuntimeHost:
    def __init__(self, config: ConfigSnapshot, mirror: LockedCacheMirror,
                 effects: RuntimeEffects, checkpoint: _Checkpoint,
                 projector: CoalescingCacheProjector, owner: _Owner,
                 scheduler: _Scheduler) -> None:
        self._config = config
        self._lock = RLock()
        self._started = False
        self._stopped = False
        self._ticking = False
        self._restored = False
        self.scheduler = cast(ProbeScheduler, cast(object, scheduler))
        self._transports: dict[str, str] = {}
        self.epoch_owner = EpochOwner(initial_epoch=1)
        self.owner = cast(PairHealthOwner, cast(object, owner))
        self.effects = effects
        self.checkpoint = cast(HealthCheckpointStore, cast(object, checkpoint))
        self.projector = projector
        self._mirror = mirror
        self.lifecycle = RuntimeLifecycle(cast(RuntimeHost, cast(object, self)))

    @property
    def mirror(self) -> LockedCacheMirror:
        return self._mirror

    def _refresh_wiring(self) -> None:
        pass

    def _reload(self, now: float) -> bool:
        _ = self.lifecycle.restore(now)
        return True

    def tick(self, now_s: float | None = None) -> int:
        del now_s
        return 0

    def start(self) -> None:
        _ = (self._refresh_wiring, self._reload)
        _ = self.lifecycle.start(NOW)

    def stop(self) -> bool:
        return self.lifecycle.stop(NOW)

def _foreign_record() -> dict[str, object]:
    return {"expires_at": NOW + 600.0, "reason": "quota"}

def _tombstone(*, epoch: int = 96, version: int = 1) -> dict[str, object]:
    return {
        "mirror_boot_id": "sq-boot",
        "mirror_epoch": epoch,
        "mirror_version": version,
    }

def _sq_active(*, epoch: int = 96, version: int = 1) -> dict[str, object]:
    return {
        **_tombstone(epoch=epoch, version=version),
        "expires_at": NOW + 600.0,
        "reason": "sliding_quarantine",
    }

def _write_cache(path: Path, entries: dict[str, object],
                 tombstones: dict[str, object] | None = None) -> None:
    data: dict[str, object] = dict(entries)
    if tombstones is not None:
        data["_tombstones"] = tombstones
    _ = path.write_text(json.dumps(data), encoding="utf-8")

def _ignore_records(_records: object) -> dict[str, object]:
    return {}

def _flush_effects(tmp_path: Path, mirror: LockedCacheMirror,
                   projector: CoalescingCacheProjector) -> RuntimeEffects:
    fake = object()
    return RuntimeEffects(
        owner=cast(PairHealthOwner, fake),
        epoch_owner=cast(EpochOwner, fake),
        checkpoint=cast(HealthCheckpointStore, fake),
        projector=projector,
        mirror=mirror,
        checkpoint_path=tmp_path / "checkpoint.json",
        config=ConfigSnapshot(),
    )

def _restart_runtime(tmp_path: Path, mirror: LockedCacheMirror,
                     saved: CheckpointEnvelope, live: PairHealthRecord,
                     monkeypatch: pytest.MonkeyPatch) -> tuple[_RuntimeHost, CoalescingCacheProjector]:
    def restored_records(_records: object) -> tuple[PairHealthRecord, ...]:
        return (live,)

    monkeypatch.setattr(runtime_effects_module, "records_to_entries", _ignore_records)
    monkeypatch.setattr(lifecycle_module, "entries_to_records", restored_records)
    owner = _Owner()
    checkpoint = _Checkpoint(saved)
    projector = CoalescingCacheProjector()
    scheduler = _Scheduler()
    config = replace(ConfigSnapshot(), enabled=False, tick_interval_s=3600.0)
    effects = RuntimeEffects(
        owner=cast(PairHealthOwner, cast(object, owner)),
        epoch_owner=EpochOwner(initial_epoch=1),
        checkpoint=cast(HealthCheckpointStore, cast(object, checkpoint)),
        projector=projector,
        mirror=mirror,
        checkpoint_path=tmp_path / "checkpoint.json",
        config=config,
    )
    host = _RuntimeHost(config, mirror, effects, checkpoint, projector, owner, scheduler)
    return host, projector

def test_quota_record_preserves_mirror_tombstone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """По B-01 при продлении квоты проверяем сохранение защиты поколений SQ вместо её сброса."""
    path = tmp_path / "quota.json"
    mirror = LockedCacheMirror(path, max_keys=1)
    assert mirror.clear_key("compacted", ("old-boot", 95, 1), NOW)
    assert mirror.clear_key(KEY, ("old-boot", 96, 1), NOW)
    monkeypatch.setattr("time.time", lambda: NOW)
    quota = QuotaCircuitBreakerCache(path)
    quota.record_429(KEY, ttl_s=30, reason="quota")
    assert mirror.read_active(NOW)[KEY]["expires_at"] == NOW + 30
    quota.record_429(KEY, ttl_s=600, reason="quota")
    reopened = LockedCacheMirror(path)
    assert reopened.read_active(NOW + 30)[KEY] == _foreign_record()
    assert reopened.generation_high_water_mark() == 96
    expired = NOW + 600
    stale = (
        CacheProjectionDelta(KEY, "set", expired + 60, "old-boot", 96, 1),
        CacheProjectionDelta("compacted", "set", expired + 60, "old-boot", 95, 2),
    )
    result = reopened.apply_deltas(stale, expired)
    assert (result.applied, result.rejected) == (0, 2)
    assert reopened.generation_high_water_mark() == 96
    assert reopened.read_active(expired) == {}

def test_foreign_overlap_is_readable_and_healed(tmp_path: Path) -> None:
    path = tmp_path / "quota.json"
    foreign = _foreign_record()
    _write_cache(path, {KEY: foreign}, {KEY: _tombstone()})
    mirror = LockedCacheMirror(path)
    assert mirror.generation_high_water_mark() == 96
    assert mirror.read_active(NOW)[KEY] == foreign
    result = mirror.apply_deltas((), NOW)
    assert (result.applied, result.rejected, result.pruned) == (0, 0, 0)
    raw = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    assert raw[KEY] == foreign
    assert KEY not in cast(dict[str, object], raw["_tombstones"])
    _write_cache(path, {KEY: _sq_active()}, {KEY: _tombstone()})
    with pytest.raises(CacheLockError, match="Ключ одновременно активен и удалён"):
        _ = mirror.apply_deltas((), NOW)

def test_expired_foreign_overlap_preserves_tombstone_fence(tmp_path: Path) -> None:
    path = tmp_path / "expired-foreign.json"
    foreign = _foreign_record()
    foreign["expires_at"] = NOW - 1.0
    _write_cache(path, {KEY: foreign}, {KEY: _tombstone(epoch=98, version=2)})
    mirror = LockedCacheMirror(path)
    assert mirror.generation_high_water_mark() == 98
    result = mirror.apply_deltas((), NOW)
    assert (result.applied, result.rejected, result.pruned) == (0, 0, 0)
    reopened = LockedCacheMirror(path)
    assert reopened.generation_high_water_mark() == 98
    assert reopened.read_active(NOW) == {}
    raw = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    assert KEY not in raw
    assert KEY in cast(dict[str, object], raw["_tombstones"])
    stale_97 = _delta(
        KEY, "set", "old-boot", 97, 1, NOW + 600.0, "sliding_quarantine"
    )
    assert reopened.apply_deltas((stale_97,), NOW).rejected == 1
    assert reopened.read_active(NOW) == {}

@pytest.mark.parametrize("overlap", [False, True])
def test_restart_reprojects_live_pair_with_foreign_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overlap: bool,
) -> None:
    path = tmp_path / "quota.json"
    foreign = _foreign_record()
    tombstones = {KEY: _tombstone()} if overlap else None
    _write_cache(path, {KEY: foreign}, tombstones)
    live = PairHealthRecord(
        pair=PAIR, state=HealthState.LIVE, version=1, epoch=97, quarantine_until_s=0.0
    )
    saved = CheckpointEnvelope("old-boot", 95, NOW - 1.0, {KEY: {"state": "LIVE"}})
    restarted, projector = _restart_runtime(tmp_path, LockedCacheMirror(path), saved, live, monkeypatch)
    try:
        restarted.start()
        assert projector.drain(128) == ()
        assert restarted.mirror.read_active(NOW)[KEY] == foreign
    finally:
        _ = restarted.stop()

def test_set_delta_confirms_foreign_active_record(tmp_path: Path) -> None:
    path = tmp_path / "quota.json"
    foreign = _foreign_record()
    _write_cache(path, {KEY: foreign})
    mirror = LockedCacheMirror(path)
    projector = CoalescingCacheProjector()
    effects = _flush_effects(tmp_path, mirror, projector)
    _ = projector.enqueue_delta(
        _delta(KEY, "set", "new-boot", 97, 1, NOW + 600.0, "sliding_quarantine")
    )
    assert effects.flush(NOW, force=True)
    assert mirror.read_active(NOW)[KEY] == foreign
    assert projector.drain(128) == ()

@pytest.mark.parametrize("winner", ["active", "tombstone"])
def test_stale_sq_delta_still_rejected(tmp_path: Path, winner: str) -> None:
    path = tmp_path / "quota.json"
    if winner == "active":
        _write_cache(path, {KEY: _sq_active(epoch=98, version=2)})
    else:
        _write_cache(path, {}, {KEY: _tombstone(epoch=98, version=2)})
    mirror = LockedCacheMirror(path)
    projector = CoalescingCacheProjector()
    effects = _flush_effects(tmp_path, mirror, projector)
    _ = projector.enqueue_delta(
        _delta(KEY, "set", "old-boot", 97, 1, NOW + 600.0, "sliding_quarantine")
    )
    with pytest.raises(CacheLockError, match="SQ cache projection rejected"):
        _ = effects.flush(NOW, force=True)
    assert len(projector.drain(128)) == 1
