"""Контракт владения квотами и проекцией SQ на одном поколении."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from core.sq_cache_lock import is_owned_record
from core.sq_cache_projection import CacheProjectionDelta
from core.sq_checkpoint import CheckpointEnvelope, records_to_entries
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, PairKey
from tests.sq_test_support import FakeClock

if TYPE_CHECKING:
    from server import QuotaCircuitBreakerCache

pytestmark = pytest.mark.strict_leak_check

NOW = 1_750_000_000.0
PAIR = PairKey("model", "transport")
KEY = f"{PAIR.model_id}@{PAIR.transport_id}"
SAVED_EPOCH = 96
SAVED_VERSION = 7
SAVED_BOOT = "saved-boot"
SQ_DEADLINE = NOW + 120.0
MAX_PAIRS = 128


class _Config(SlidingQuarantineConfigAdapter):
    """Фиксирует политику SQ на время синхронного сценария."""

    def current(self, now_s: float | None = None) -> ConfigSnapshot:
        return ConfigSnapshot(enabled=True, probe_interval_s=60.0, max_pairs=MAX_PAIRS)


@pytest.fixture(name="isolate_parity_dotenv", autouse=True)
def isolate_sq_dotenv(
    guarded_monkeypatch: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Привязывает dotenv после снимка окружения для проверки утечек pytest."""
    dotenv = tmp_path / "empty.env"
    dotenv.touch()
    monkeypatch.setenv("BRIDGE_DOTENV_PARITY_PATH", str(dotenv))


def new_runtime(directory: Path) -> SlidingQuarantineRuntime:
    """Создаёт SQ с явными путями и без фонового тикера."""
    directory.mkdir(exist_ok=True)
    return SlidingQuarantineRuntime(
        config_adapter=_Config(),
        cache_path=directory / "quota.json",
        checkpoint_path=directory / "health.json",
    )


def save_quarantined_pair(runtime: SlidingQuarantineRuntime) -> None:
    """Готовит прежний чекпоинт с одной карантинной парой."""
    record = PairHealthRecord(
        pair=PAIR,
        state=HealthState.QUARANTINED,
        epoch=SAVED_EPOCH,
        version=SAVED_VERSION,
        quarantine_started_at_s=NOW - 10.0,
        quarantine_until_s=SQ_DEADLINE,
    )
    saved = CheckpointEnvelope(
        SAVED_BOOT, SAVED_EPOCH, NOW - 1.0, records_to_entries((record,))
    )
    assert runtime.checkpoint.save(saved)


def legacy_cache(path: Path) -> QuotaCircuitBreakerCache:
    """Даёт и конструктору, и синглтону при импорте явный тестовый путь."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(path))
        from server import QuotaCircuitBreakerCache

    return QuotaCircuitBreakerCache(path)


def _write_unowned(path: Path, reason: str, expires_at: float) -> None:
    """Записывает исторический legacy-формат без stamp и tombstone."""
    payload = {KEY: {"reason": reason, "expires_at": expires_at}}
    _ = path.write_text(json.dumps(payload), encoding="utf-8")


def _assert_quarantine_projected(runtime: SlidingQuarantineRuntime) -> None:
    """Сверяет решение о допуске, снимок владельца и поколение проекции."""
    decision = runtime.decide_route(PAIR.model_id, PAIR.transport_id, NOW)
    assert (decision.allow, decision.state) == (False, HealthState.QUARANTINED)
    record = runtime.owner.snapshot(PAIR)
    assert record is not None
    assert (record.version, record.quarantine_until_s) == (SAVED_VERSION, SQ_DEADLINE)
    active = runtime.mirror.read_active(NOW)[KEY]
    stamp = runtime.epoch_owner.current()
    assert is_owned_record(active)
    assert active["mirror_boot_id"] == stamp.boot_id
    assert active["mirror_epoch"] == record.epoch == decision.epoch == stamp.epoch
    assert active["mirror_version"] == SAVED_VERSION


@pytest.mark.parametrize(
    "reason", ["quota", "rate_limit"], ids=["A1-quota", "A3-rate-limit"]
)
def test_t1_baseline_repro_note(tmp_path: Path, reason: str) -> None:
    """На 5cf70ae2 A1/A3 дают CacheLockError в restore, A2 теряет SQ-проекцию.

    На той же базе A4 теряет stamp, A5 исчерпывает max_keys.
    Здесь один экземпляр SQ восстанавливается из своего чекпоинта.
    """
    runtime = new_runtime(tmp_path)
    save_quarantined_pair(runtime)
    _write_unowned(runtime.mirror.cache_path, reason, NOW - 1.0)

    runtime.lifecycle.restore(NOW)
    assert runtime.effects.flush(NOW, force=True)
    _assert_quarantine_projected(runtime)
    for pair in (
        PairKey(PAIR.model_id, "healthy"),
        PairKey("other", PAIR.transport_id),
    ):
        healthy = runtime.decide_route(pair.model_id, pair.transport_id, NOW)
        assert (healthy.allow, healthy.state) == (True, HealthState.LIVE)


def test_active_unowned_quota_coexists_with_sq_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A2. Восстановление SQ сохраняет абсолютный дедлайн квоты той же пары."""
    runtime = new_runtime(tmp_path)
    path = tmp_path / "quota.json"
    save_quarantined_pair(runtime)
    deadline = NOW + 600.0
    _write_unowned(path, "quota", deadline)
    clock = FakeClock(NOW)
    monkeypatch.setattr("time.time", clock)
    assert legacy_cache(path).is_blocked(KEY)

    runtime.lifecycle.restore(NOW)
    assert runtime.effects.flush(NOW, force=True)
    clock.now_s = deadline - 1.0
    assert legacy_cache(path).is_blocked(KEY)
    clock.now_s = deadline
    assert not legacy_cache(path).is_blocked(KEY)
    clock.now_s = NOW
    _assert_quarantine_projected(runtime)


def test_legacy_record_429_preserves_active_sq_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A4. Новая квота сохраняет SQ-запись и защиту от дельты старой эпохи."""
    runtime = new_runtime(tmp_path)
    save_quarantined_pair(runtime)
    runtime.lifecycle.restore(NOW)
    mirror, path = runtime.mirror, tmp_path / "quota.json"
    fence = mirror.generation_high_water_mark()
    assert fence > SAVED_EPOCH
    active = mirror.read_active(NOW)
    assert is_owned_record(active[KEY])
    clock = FakeClock(NOW)
    monkeypatch.setattr("time.time", clock)

    legacy_cache(path).record_429(KEY, ttl_s=30.0, reason="quota")

    assert legacy_cache(path).is_blocked(KEY)
    assert mirror.generation_high_water_mark() == fence
    assert mirror.read_active(NOW) == active
    clock.now_s = NOW + 31.0
    assert not legacy_cache(path).is_blocked(KEY)
    before = mirror.cache_path.read_bytes()
    stale = CacheProjectionDelta(KEY, "set", NOW + 600.0, SAVED_BOOT, SAVED_EPOCH, 999)
    result = mirror.apply_deltas((stale,), clock.now_s)
    assert (result.applied, result.rejected) == (0, 1)
    assert mirror.cache_path.read_bytes() == before


def test_full_old_tombstones_leave_room_for_new_pair(tmp_path: Path) -> None:
    """A5/B-07. При max_pairs=128 старая история не занимает места новой пары."""
    runtime = new_runtime(tmp_path)
    mirror = runtime.mirror
    old_keys = tuple(f"old-{index}@transport" for index in range(MAX_PAIRS))
    stamp = {
        "mirror_boot_id": SAVED_BOOT,
        "mirror_epoch": SAVED_EPOCH,
        "mirror_version": SAVED_VERSION,
    }
    legacy = {"_tombstones": dict.fromkeys(old_keys, stamp)}
    _ = mirror.cache_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert mirror.generation_high_water_mark() == SAVED_EPOCH
    save_quarantined_pair(runtime)

    runtime.lifecycle.restore(NOW)

    _assert_quarantine_projected(runtime)
    before = mirror.cache_path.read_bytes()
    stale = tuple(
        CacheProjectionDelta(key, "set", SQ_DEADLINE, SAVED_BOOT, SAVED_EPOCH, 999)
        for key in (old_keys[0], "unseen@transport")
    )
    result = mirror.apply_deltas(stale, NOW)
    assert (result.applied, result.rejected) == (0, 2)
    assert mirror.cache_path.read_bytes() == before
    assert set(mirror.read_active(NOW)) == {KEY}
