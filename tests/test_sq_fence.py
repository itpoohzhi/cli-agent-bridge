"""Контракт границы поколений и восстановления карантина SQ."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.sq_cache_lock import LockedCacheMirror, Stamp
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_probe_contract import BackendKind, ProbeTarget
from core.sq_types import HealthState, Outcome, ProbeResult
from tests.sq_test_support import FakeClock
from tests.test_sq_mirror_unowned import (
    KEY,
    NOW,
    PAIR,
    SAVED_BOOT,
    SAVED_EPOCH,
    SAVED_VERSION,
    SQ_DEADLINE,
    isolate_sq_dotenv as isolate_sq_dotenv,
    legacy_cache,
    new_runtime,
    save_quarantined_pair,
)

pytestmark = pytest.mark.strict_leak_check


@pytest.mark.parametrize(
    "published_action", ["set", "clear"], ids=["active", "tombstone"]
)
@pytest.mark.parametrize("stale_action", ["set", "clear"])
@pytest.mark.parametrize(
    "stale_stamp",
    [
        pytest.param((SAVED_BOOT, SAVED_EPOCH - 1, 999), id="older-epoch"),
        pytest.param(("foreign-boot", SAVED_EPOCH, 999), id="foreign-boot"),
        pytest.param((SAVED_BOOT, SAVED_EPOCH, SAVED_VERSION - 1), id="older-seq"),
    ],
)
def test_stale_sq_delta_still_rejected(
    tmp_path: Path, published_action: str, stale_action: str, stale_stamp: Stamp
) -> None:
    """Замена и удаление со старым stamp сохраняют состояние и байты зеркала."""
    path = tmp_path / "quota.json"
    mirror = LockedCacheMirror(path)
    current = CacheProjectionDelta(
        KEY, published_action, SQ_DEADLINE, SAVED_BOOT, SAVED_EPOCH, SAVED_VERSION
    )
    assert mirror.apply_deltas((current,), NOW).applied == 1
    before_bytes = path.read_bytes()
    before_active = mirror.read_active(NOW)
    assert (KEY in before_active) == (published_action == "set")
    reopened = LockedCacheMirror(path)
    stale = CacheProjectionDelta(KEY, stale_action, NOW + 600.0, *stale_stamp)

    result = reopened.apply_deltas((stale,), NOW)

    assert (result.applied, result.rejected) == (0, 1)
    assert reopened.generation_high_water_mark() == SAVED_EPOCH
    assert reopened.read_active(NOW) == before_active
    assert path.read_bytes() == before_bytes


def test_record_429_preserves_tombstone_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Заменяет оракул сброса high-water mark из test_quota_record_clears_mirror_tombstone."""
    path = tmp_path / "quota.json"
    mirror = LockedCacheMirror(path)
    assert mirror.clear_key(KEY, (SAVED_BOOT, SAVED_EPOCH, SAVED_VERSION), NOW)
    assert mirror.generation_high_water_mark() == SAVED_EPOCH
    clock = FakeClock(NOW)
    monkeypatch.setattr("time.time", clock)

    legacy_cache(path).record_429(KEY, ttl_s=30.0, reason="quota")

    assert legacy_cache(path).is_blocked(KEY)
    reopened = LockedCacheMirror(path)
    assert reopened.generation_high_water_mark() == SAVED_EPOCH
    clock.now_s = NOW + 31.0
    assert not legacy_cache(path).is_blocked(KEY)
    stale = CacheProjectionDelta(
        KEY, "set", SQ_DEADLINE, "old-boot", SAVED_EPOCH - 1, 999
    )
    assert reopened.apply_deltas((stale,), clock.now_s).rejected == 1
    assert reopened.read_active(clock.now_s) == {}


def test_failed_restore_before_replace_keeps_disk_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Отказ перед заменой файла с проекцией оставляет прежние байты и эпоху."""
    runtime = new_runtime(tmp_path)
    save_quarantined_pair(runtime)
    mirror, checkpoint_path = runtime.mirror, runtime.effects.checkpoint_path
    current = CacheProjectionDelta(
        KEY, "set", SQ_DEADLINE, SAVED_BOOT, SAVED_EPOCH, SAVED_VERSION
    )
    assert mirror.apply_deltas((current,), NOW).applied == 1
    cache_path = mirror.cache_path
    before_cache, before_checkpoint = (
        cache_path.read_bytes(),
        checkpoint_path.read_bytes(),
    )
    replace_file = os.replace

    def fail_projection_replace(source: str | Path, destination: str | Path) -> None:
        """Перехватывает публикацию зеркала или общего снимка с проекцией."""
        target = Path(destination)
        if target == cache_path or (
            target == checkpoint_path
            and b'"sliding_quarantine"' in Path(source).read_bytes()
        ):
            raise OSError("сбой перед публикацией SQ")
        replace_file(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_projection_replace)
        with pytest.raises(OSError, match="сбой перед публикацией SQ"):
            runtime.lifecycle.restore(NOW)

    assert cache_path.read_bytes() == before_cache
    assert mirror.generation_high_water_mark() == SAVED_EPOCH
    saved = runtime.checkpoint.load(NOW)
    assert saved is not None
    assert saved.epoch == SAVED_EPOCH
    assert checkpoint_path.read_bytes() == before_checkpoint


class _SuccessfulProbe:
    """Подменяет только транспорт физической пробы."""

    def __init__(self) -> None:
        self.targets: list[ProbeTarget] = []

    def ready(self, target: ProbeTarget) -> bool:
        return target.pair == PAIR

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        self.targets.append(target)
        return ProbeResult(target.pair, target.epoch, Outcome.SUCCESS, now_s)


def test_seed_and_legacy_quota_wait_for_successful_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Перенос снимка, запись 429 и истечение квоты сохраняют карантин до пробы."""
    donor = new_runtime(tmp_path / "donor")
    save_quarantined_pair(donor)
    donor.lifecycle.restore(NOW)
    assert not donor.decide_route(PAIR.model_id, PAIR.transport_id, NOW).allow
    source = donor.effects.checkpoint_path
    donor_bytes = source.read_bytes()
    target = new_runtime(tmp_path / "target")
    probe = _SuccessfulProbe()
    target.register_transport(PAIR.transport_id, BackendKind.PASSTHROUGH.value, probe)
    clock = FakeClock(NOW)
    monkeypatch.setattr("time.time", clock)
    quota_path = tmp_path / "target" / "quota.json"
    legacy_cache(quota_path).record_429(KEY, ttl_s=20.0, reason="quota")

    _ = target.effects.checkpoint_path.write_bytes(donor_bytes)
    target.lifecycle.restore(NOW)
    seeded = target.decide_route(PAIR.model_id, PAIR.transport_id, NOW)
    assert (seeded.allow, seeded.state) == (False, HealthState.QUARANTINED)

    legacy_cache(quota_path).record_429(KEY, ttl_s=30.0, reason="quota")
    renewed = target.decide_route(PAIR.model_id, PAIR.transport_id, NOW)
    assert (renewed.allow, renewed.state) == (False, HealthState.QUARANTINED)
    clock.now_s = NOW + 31.0
    assert not legacy_cache(quota_path).is_blocked(KEY)
    expired = target.decide_route(PAIR.model_id, PAIR.transport_id, clock.now_s)
    assert (expired.allow, expired.state) == (False, HealthState.QUARANTINED)
    assert not probe.targets

    assert target.tick(NOW + 60.0) == 1
    assert [(attempt.pair, attempt.epoch) for attempt in probe.targets] == [
        (PAIR, seeded.epoch)
    ]
    recovered = target.decide_route(PAIR.model_id, PAIR.transport_id, NOW + 60.0)
    assert (recovered.allow, recovered.state) == (True, HealthState.LIVE)
    assert source.read_bytes() == donor_bytes
