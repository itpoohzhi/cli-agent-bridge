"""W24: горячее переключение, барьер старых проб и совместимость трекеров."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from core.http_post_routing import PostRoute, _penalty_allowed
from core.model_penalty import ModelPenaltyTracker
from core.quarantine_machine import QuarantineConfig
from core.quarantine_v2_adapter import QuarantineV2Settings, QuarantineV2Tracker
from core.sq_checkpoint_codec import (
    CheckpointEntry, CheckpointEnvelope, encode_checkpoint,
    export_checkpoint_v2, validate_envelope,
)
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_probe_contract import ProbeTarget
from core.sq_runtime_lifecycle import RuntimeLifecycle
from sq_test_support import SqPaths, Stoppable, sq_isolation as sq_isolation, sq_runtimes as sq_runtimes
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey, ProbeResult

_PAIR = PairKey("w24-model", "bridge")

def _wait_for_stop(lifecycle: RuntimeLifecycle) -> None:
    """Keep the worker controlled; tests explicitly dispatch each wave."""
    lifecycle.stop_event.wait()

@pytest.fixture(autouse=True)
def _isolate(sq_isolation: SqPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    """VER-010: protect shared cache and pause automatic dispatch."""
    sq_isolation.dynamic_config.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", "bridge")
    monkeypatch.setattr(RuntimeLifecycle, "_run", _wait_for_stop)

@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
            sq_runtimes: list[Stoppable]) -> SlidingQuarantineRuntime:
    """Подключает изолированный runtime к настоящим фасадам трекеров."""
    from core import sq_composition

    result = SlidingQuarantineRuntime(
        cache_path=tmp_path / "quota.json", checkpoint_path=tmp_path / "checkpoint.json",
    )
    sq_runtimes.append(result)
    monkeypatch.setattr(sq_composition, "_runtime", result)
    return result

def _flip(runtime: SlidingQuarantineRuntime, path: Path, enabled: bool) -> None:
    """Публикует JSON и проверяет применение за секунду без сброса кэшей."""
    started = time.monotonic()
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps({
        "BRIDGE_SLIDING_QUARANTINE_ENABLED": enabled,
        "sliding_quarantine": {"failure_threshold": 1, "probe_interval_s": 0.0},
    }), encoding="utf-8")
    pending.replace(path)
    while runtime.is_enabled() != enabled:
        assert time.monotonic() - started <= 1.0, "Флаг не применился за секунду"
        time.sleep(0.01)
    assert time.monotonic() - started <= 1.0

def _cache(runtime: SlidingQuarantineRuntime) -> dict[str, object]:
    """Читает реальный локальный файл, сохраняя служебные tombstone."""
    return cast(dict[str, object], json.loads(runtime.mirror.cache_path.read_text(encoding="utf-8")))

class _HeldProbe:
    """Удерживает физическую пробу до явного разрешения теста."""

    def __init__(self) -> None:
        """Создаёт управляемые барьеры и журнал фактических результатов."""
        self.entered = Event()
        self.release = Event()
        self.results: list[ProbeResult] = []

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Возвращает успех старой эпохи после снятия барьера."""
        self.entered.set()
        assert self.release.wait(timeout=3.0), "Проба не получила разрешение"
        result = ProbeResult(target.pair, target.epoch, Outcome.SUCCESS, now_s)
        self.results.append(result)
        return result

def _off_during_probe(runtime: SlidingQuarantineRuntime, config: Path,
                      monkeypatch: pytest.MonkeyPatch) -> ProbeResult:
    """QA-003: выключение очищает зеркало и отбрасывает запоздалый успех."""
    probe = _HeldProbe()
    runtime.register_transport("bridge", "other", probe)
    runtime.record_outcome(_PAIR, Outcome.FAIL_429)
    assert "w24-model@bridge" in _cache(runtime)
    old_epoch = runtime.epoch_owner.epoch
    apply_result = Mock(wraps=runtime.owner.apply_probe_result)
    monkeypatch.setattr(runtime.owner, "apply_probe_result", apply_result)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(runtime.tick)
        try:
            assert probe.entered.wait(timeout=1.0)
            assert runtime.scheduler.stats()[0] == 1
            record = runtime.owner.snapshot(_PAIR)
            assert record is not None and record.state is HealthState.PROBING
            _flip(runtime, config, False)
            assert runtime.epoch_owner.epoch == old_epoch + 1
            assert "w24-model@bridge" not in _cache(runtime)
            decision = runtime.decide_route(_PAIR.model_id, _PAIR.transport_id)
            assert decision.allow and decision.reason == "disabled"
            cleared = runtime.owner.snapshot(_PAIR)
        finally:
            probe.release.set()
        assert future.result(timeout=1.0) == 1
    assert len(probe.results) == 1 and probe.results[0].epoch == old_epoch
    assert not runtime.epoch_owner.accept_probe_result(probe.results[0])
    assert apply_result.call_count == 0
    assert runtime.owner.snapshot(_PAIR) == cleared
    assert "w24-model@bridge" not in _cache(runtime)
    assert runtime.scheduler.stats() == (0, 0)
    return probe.results[0]

def _assert_restart(runtime: SlidingQuarantineRuntime, tmp_path: Path,
                    stale: ProbeResult, runtimes: list[Stoppable]) -> None:
    """Восстанавливает карантин в новой загрузке и проверяет оба барьера отдельно."""
    before = runtime.owner.snapshot(_PAIR)
    saved = runtime.checkpoint.load()
    assert before is not None and saved is not None and saved.records
    old_boot = runtime.epoch_owner.boot_id
    old_result = replace(stale, epoch=runtime.epoch_owner.epoch)
    restarted = SlidingQuarantineRuntime(
        cache_path=tmp_path / "quota.json", checkpoint_path=tmp_path / "checkpoint.json",
    )
    runtimes.append(restarted)
    runtime.stop()
    restarted.start()
    assert restarted.epoch_owner.boot_id != old_boot
    assert restarted.epoch_owner.epoch > saved.epoch
    restored = restarted.owner.snapshot(_PAIR)
    # Диагностические поля намеренно не входят в долговечную схему снимка.
    assert restored == replace(before, epoch=restarted.epoch_owner.epoch,
                               last_outcome=None, last_detail="")
    assert not restarted.decide_route(_PAIR.model_id, _PAIR.transport_id).allow
    assert "w24-model@bridge" in _cache(restarted)
    current_result = replace(old_result, epoch=restarted.epoch_owner.epoch)
    accepted = [restarted.epoch_owner.accept_probe_result(result, boot)
                for result, boot in ((stale, old_boot), (old_result, old_boot),
                                     (old_result, restarted.epoch_owner.boot_id),
                                     (current_result, old_boot))]
    assert sum(accepted) == 0
    unchanged, effects = restarted.owner.apply_probe_result(old_result)
    assert unchanged == restored and effects == ()
    assert restarted.epoch_owner.accept_probe_result(
        current_result, restarted.epoch_owner.boot_id,
    )
    assert restarted.owner.snapshot(_PAIR) == restored

def test_on_off_on_restart(runtime: SlidingQuarantineRuntime, tmp_path: Path,
                           monkeypatch: pytest.MonkeyPatch,
                           sq_runtimes: list[Stoppable]) -> None:
    """QA-003: живой цикл OFF → ON → OFF → ON → restart без старых повышений."""
    config = tmp_path / "dynamic.json"
    assert not runtime.is_enabled()
    _flip(runtime, config, True)
    runtime.start()
    stale = _off_during_probe(runtime, config, monkeypatch)
    _flip(runtime, config, True)
    runtime.record_outcome(_PAIR, Outcome.FAIL_429)
    assert not runtime.decide_route(_PAIR.model_id, _PAIR.transport_id).allow
    _assert_restart(runtime, tmp_path, stale, sq_runtimes)

def _trackers(tmp_path: Path) -> tuple[ModelPenaltyTracker, QuarantineV2Tracker]:
    """Создаёт оба настоящих legacy-трекера с локальными хранилищами."""
    v1 = ModelPenaltyTracker(tmp_path / "v1.json", max_start_fails=1, cooldown_seconds=300)
    state_dir = tmp_path / "v2"
    state_dir.mkdir()
    excludes = tmp_path / "excludes.json"
    excludes.write_text('{"version": 1, "entries": {}}', encoding="utf-8")
    settings = QuarantineV2Settings(
        state_dir=state_dir, hard_exclude_path=excludes, model_notes_path=None,
        default_transport="bridge", tick_interval_s=1.0, gc_interval_s=10.0,
        cfg=QuarantineConfig(MODE="enforcing"),
    )
    return v1, QuarantineV2Tracker(settings)

def _route(tracker: ModelPenaltyTracker | QuarantineV2Tracker, model: str) -> PostRoute:
    """Подставляет только HTTP-порты, оставляя настоящий код допуска без server."""
    handler = SimpleNamespace(_send=Mock(), _reject=Mock())
    ingress = SimpleNamespace(
        host=SimpleNamespace(_PENALTY_TRACKER=tracker), handler=handler, provider_id="bridge",
    )
    return PostRoute(cast(Any, ingress), {}, model, model, len(model))

def _assert_cutover(runtime: SlidingQuarantineRuntime, tracker: ModelPenaltyTracker |
                    QuarantineV2Tracker) -> None:
    """Включённый фасад передаёт исходы runtime и очищает зеркало через unban."""
    route = _route(tracker, _PAIR.model_id)
    assert _penalty_allowed(route, _PAIR.model_id)
    penalized, _, _ = tracker.record_start_failure(_PAIR.model_id, "quota")
    assert penalized
    assert not runtime.decide_route(_PAIR.model_id, _PAIR.transport_id).allow
    assert not _penalty_allowed(route, _PAIR.model_id)
    assert "w24-model@bridge" in _cache(runtime)
    tracker.unpenalize_model(_PAIR.model_id)
    assert runtime.decide_route(_PAIR.model_id, _PAIR.transport_id).allow
    assert "w24-model@bridge" not in _cache(runtime)
    assert _penalty_allowed(route, _PAIR.model_id)

def test_legacy_cutover_barrier(runtime: SlidingQuarantineRuntime, tmp_path: Path) -> None:
    """Выключенный флаг сохраняет legacy; включённый передаёт решения runtime."""
    assert not runtime.is_enabled()
    trackers = _trackers(tmp_path)
    for tracker in trackers:
        assert _penalty_allowed(_route(tracker, "legacy"), "legacy")
        penalized, _, _ = (tracker.record_start_failure("legacy", "quota", 300.0)
                           if isinstance(tracker, QuarantineV2Tracker)
                           else tracker.record_start_failure("legacy", "quota"))
        assert penalized and tracker.is_penalized("legacy")[0]
        assert not _penalty_allowed(_route(tracker, "legacy"), "legacy")
        assert runtime.owner.pair_count() == 0
    _flip(runtime, tmp_path / "dynamic.json", True)
    for tracker in trackers:
        _assert_cutover(runtime, tracker)

def test_probe_recovery_clears_429_mirror(runtime: SlidingQuarantineRuntime,
                                         tmp_path: Path) -> None:
    """Успешная настоящая диспетчеризация снимает карантин и локальный 429-кэш."""
    _flip(runtime, tmp_path / "dynamic.json", True)
    probe = _HeldProbe()
    probe.release.set()
    runtime.register_transport("bridge", "other", probe)
    runtime.record_outcome(_PAIR, Outcome.FAIL_429)
    assert "w24-model@bridge" in _cache(runtime)
    assert runtime.tick() == 1
    assert len(probe.results) == 1
    assert runtime.decide_route(_PAIR.model_id, _PAIR.transport_id).allow
    assert "w24-model@bridge" not in _cache(runtime)

def test_enabled_trackers_delegate_without_legacy_entries(
    runtime: SlidingQuarantineRuntime, tmp_path: Path,
) -> None:
    """Оба трекера делегируют runtime при включении с чистым локальным кэшем."""
    trackers = _trackers(tmp_path)
    _flip(runtime, tmp_path / "dynamic.json", True)
    for tracker in trackers:
        _assert_cutover(runtime, tracker)

@pytest.mark.parametrize("schema", (1, 2))
@pytest.mark.parametrize("saved_at", (0.0, 2000.0))
def test_encode_and_export_v2_preserve_legacy_migration_parity(
    schema: int, saved_at: float,
) -> None:
    """Cycle 2: programmatic encode/export preserves legacy v1/v2 migration bounds."""
    cfg = ConfigSnapshot(
        enabled=True, failure_threshold=5, quarantine_ttl_s=300.0, probe_interval_s=300.0,
    )
    entry = CheckpointEntry(_PAIR, HealthState.QUARANTINED, 5, 2300.0, 0.0, 1, 1)
    env = CheckpointEnvelope("boot", 1, saved_at, (entry,), schema_version=schema)
    raw = json.loads(json.dumps(asdict(env)))
    drop = ("quarantine_started_at_s",) if schema == 2 else (
        "samples", "window_incomplete_until_s", "recovery_generation", "quarantine_started_at_s",
    )
    for key in drop:
        raw["records"][0].pop(key)
    dec_enc = validate_envelope(json.loads(encode_checkpoint(env, cfg)), cfg, saved_at).records[0]
    dec_raw = validate_envelope(raw, cfg, saved_at).records[0]
    v2_until = json.loads(export_checkpoint_v2(env, cfg))["records"][0]["quarantine_until_s"]
    v3_env = CheckpointEnvelope(
        "boot", 1, 2000.0, (replace(entry, quarantine_started_at_s=0.0),), schema_version=3,
    )
    v3_rec = validate_envelope(json.loads(encode_checkpoint(v3_env, cfg)), cfg, 2000.0).records[0]
    assert (dec_enc.quarantine_started_at_s, dec_enc.quarantine_until_s, v2_until,
            v3_rec.quarantine_until_s) == (
        dec_raw.quarantine_started_at_s, dec_raw.quarantine_until_s,
        dec_raw.quarantine_until_s, 1500.0,
    )
