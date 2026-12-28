"""Изолированные интеграционные тесты допуска по 429-квотам и инвариантов SQ."""

from __future__ import annotations

import importlib
import json
import math
import pkgutil
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import Any

import core
import pytest
from core.model_notes_filter import ModelNotesFilter
from core.model_penalty_sq import ModelPenaltySQ
from core.sq_health_owner import PairHealthOwner
from core.sq_policy import validate_policy_config
from core.sq_route_gate import _evaluate_pairs
from core.sq_single_route_gate import SingleRouteProbeGate
from core.sq_transition import PairHealthRecord
from core.sq_types import (
    ConfigSnapshot,
    Decision,
    HealthState,
    Outcome,
    PairKey,
    ProbeResult,
)

_NOW = 1_760_000_000.0
_HOLD_48H = 48.0 * 3600.0
_HOLD_24H = 24.0 * 3600.0
_HOLD_1H = 3600.0
_MODEL = "claude-haiku-5-5"
_PRIMARY = "claude-p"
_SIBLING = "opencode-go-claude"


def _load_core_attr(preferred: tuple[str, ...], attr: str) -> Any:
    """Находит реальный символ в core без хардкода пути непереданных модулей."""
    for mod_name in preferred:
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError:
            continue
        if hasattr(mod, attr):
            return getattr(mod, attr)
    needle_cls = f"class {attr}"
    needle_def = f"def {attr}"
    for pkg_dir in core.__path__:
        for info in pkgutil.iter_modules([pkg_dir]):
            src_path = Path(pkg_dir) / f"{info.name}.py"
            if not src_path.is_file():
                continue
            text = src_path.read_text(encoding="utf-8", errors="ignore")
            if needle_cls not in text and needle_def not in text:
                continue
            mod = importlib.import_module(f"core.{info.name}")
            if hasattr(mod, attr):
                return getattr(mod, attr)
    raise ImportError(f"Не найден символ {attr} в пакете core")


_QUOTA_CACHE_CLS: Any = _load_core_attr(
    ("core.quota_cb_cache", "core.quota_circuit_breaker", "core.quota_cb"),
    "QuotaCircuitBreakerCache",
)
_RECORDS_TO_ENTRIES: Any = _load_core_attr(
    ("core.sq_checkpoint", "core.sq_checkpoint_codec", "core.sq_codec"),
    "records_to_entries",
)
_ENCODE_CHECKPOINT: Any = _load_core_attr(
    ("core.sq_checkpoint", "core.sq_checkpoint_codec", "core.sq_codec"),
    "encode_checkpoint",
)


class _DummyIngress:
    """Weakref-совместимый маркер входного запроса."""


class _EpochOwner:
    """Минимальный держатель текущей эпохи runtime."""

    def __init__(self, epoch: int = 1) -> None:
        self.epoch = epoch


class _HarnessRuntime:
    """Лёгкая обёртка вокруг реальных PairHealthOwner и SingleRouteProbeGate."""

    def __init__(self, owner: PairHealthOwner, config: ConfigSnapshot, epoch: int = 1) -> None:
        self._lock = RLock()
        self._config = config
        self.owner = owner
        self.single_route_gate = SingleRouteProbeGate()
        self.epoch_owner = _EpochOwner(epoch)
        self.effects: Any = None
        self._restored = True

    def _reload(self, now: float) -> bool:
        _ = now
        return True

    def _effects(self, effects: tuple[object, ...], now: float) -> None:
        _ = (effects, now)

    def set_config(self, config: ConfigSnapshot, epoch: int) -> None:
        self._config = config
        self.epoch_owner.epoch = epoch

    def decide_route(self, model_id: str, transport_id: str) -> Decision:
        return self.owner.decide(PairKey(model_id, transport_id), time.time(), self.epoch_owner.epoch)

    def record_outcome(
        self, pair: PairKey, outcome: Outcome, retry_after_s: float | None = None
    ) -> None:
        if outcome is Outcome.SUCCESS:
            self.owner.record_traffic_success(pair, time.time(), self.epoch_owner.epoch)
            return
        self.owner.record_traffic_failure(
            pair, outcome, time.time(), self.epoch_owner.epoch, retry_after_s=retry_after_s
        )

    def unban(self, pair: PairKey) -> None:
        self.owner.manual_unban(pair, time.time(), self.epoch_owner.epoch)


def _base_config(*, respect_quota_signal: bool = True, single_route: bool = True) -> ConfigSnapshot:
    base = validate_policy_config(None)
    return replace(
        base,
        enabled=True,
        probe_interval_s=60.0,
        quarantine_ttl_s=180.0,
        quota_ceiling_max_s=max(base.quota_ceiling_max_s, _HOLD_48H),
        respect_quota_signal=respect_quota_signal,
        single_route_protection_enabled=single_route,
    )


def _make_quarantined(
    owner: PairHealthOwner,
    pair: PairKey,
    at_s: float,
    epoch: int,
    *,
    final_outcome: Outcome = Outcome.FAIL_OTHER,
    retry_after_s: float | None = None,
) -> PairHealthRecord:
    rec: PairHealthRecord | None = None
    for step in range(5):
        out = final_outcome if step == 4 else Outcome.FAIL_OTHER
        ra = retry_after_s if step == 4 else None
        rec, _ = owner.record_traffic_failure(pair, out, at_s - 4.0 + step, epoch, retry_after_s=ra)
    assert rec is not None and rec.state is HealthState.QUARANTINED
    return rec


def _encode_v3(rec: PairHealthRecord) -> tuple[str, dict[str, Any]]:
    from core.sq_checkpoint_codec import CheckpointEnvelope

    entries = _RECORDS_TO_ENTRIES((rec,))
    raw = _ENCODE_CHECKPOINT(
        CheckpointEnvelope(
            "boot-1",
            rec.epoch,
            max(
                time.time(),
                rec.quarantine_started_at_s,
                max((s.at_s for s in rec.samples), default=0.0),
            ),
            entries,
        ),
        _base_config(),
    )
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8")
    elif isinstance(raw, dict):
        text = json.dumps(raw)
    else:
        text = str(raw)
    return text, json.loads(text)


def _eval_pair(
    rt: _HarnessRuntime,
    pair: PairKey,
    cache: Any,
    ingress: object | None = None,
) -> tuple[bool, int | None]:
    return _evaluate_pairs(
        rt,  # type: ignore[arg-type]
        pair.model_id,
        pair.transport_id,
        route_count=1,
        ingress=ingress,
        quota_cache=cache,
    )


@pytest.fixture(autouse=True)
def isolate_sq_runtime() -> Iterator[None]:
    """Сбрасывает глобальный sq_runtime вокруг каждого теста."""
    mod = importlib.import_module("core.sq_composition")
    reset_fn = getattr(mod, "reset_runtime", None)
    attr_name = "_RUNTIME" if hasattr(mod, "_RUNTIME") else ("_runtime" if hasattr(mod, "_runtime") else None)
    saved = getattr(mod, attr_name) if attr_name is not None else None
    try:
        if callable(reset_fn):
            reset_fn()
        yield
    finally:
        if callable(reset_fn):
            reset_fn()
        elif attr_name is not None:
            setattr(mod, attr_name, saved)


def test_scoped_notes_filter_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    cache.record_429(f"{_MODEL}@{_PRIMARY}", 1200.0)
    notes = tmp_path / "model-notes.md"
    notes.write_text("", encoding="utf-8")
    filt = ModelNotesFilter(
        path=notes,
        ttl_s=0.0,
        quota_check=lambda key: float(cache.remaining_seconds_cached(key, _NOW)) > 0.0,
    )
    assert filt.is_blocked(_MODEL, _PRIMARY) is True
    assert filt.is_blocked(_MODEL, _SIBLING) is False
    assert filt.is_blocked(_MODEL) is False
    assert filt.is_blocked(_MODEL, _PRIMARY, check_quota=False) is False


def test_aggregate_model_status_multi_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    owner = PairHealthOwner(cfg, epoch=1)
    rt = _HarnessRuntime(owner, cfg, epoch=1)
    penalty = ModelPenaltySQ()
    entry = {"routing": {"routes": [{"backend": _PRIMARY, "weight": 1}, {"backend": _SIBLING, "weight": 1}]}}

    p1 = PairKey(_MODEL, _PRIMARY)
    p2 = PairKey(_MODEL, _SIBLING)
    _make_quarantined(owner, p1, _NOW, 1, final_outcome=Outcome.FAIL_OTHER)
    one = penalty.aggregate_model_status(rt, _MODEL, entry)  # type: ignore[arg-type]
    assert one["is_penalized"] is False
    assert one["quarantined_transports"] == (_PRIMARY,)

    _make_quarantined(owner, p2, _NOW + 10.0, 1, final_outcome=Outcome.FAIL_OTHER)
    s1 = penalty.status(rt, p1, _MODEL)  # type: ignore[arg-type]
    s2 = penalty.status(rt, p2, _MODEL)  # type: ignore[arg-type]
    both = penalty.aggregate_model_status(rt, _MODEL, entry)  # type: ignore[arg-type]
    assert both["is_penalized"] is True
    assert both["quarantined_transports"] == (_PRIMARY, _SIBLING)
    expected_min = min(float(s1["penalized_until"]), float(s2["penalized_until"]))  # type: ignore[arg-type]
    assert both["penalized_until"] == pytest.approx(expected_min, abs=1e-3)


def test_single_route_gate_quota_bypass_blocked() -> None:
    cfg = _base_config(respect_quota_signal=True, single_route=True)
    pair = PairKey(_MODEL, _PRIMARY)
    rec = PairHealthRecord(
        pair=pair,
        state=HealthState.QUARANTINED,
        quarantine_started_at_s=_NOW - 120.0,
        quarantine_until_s=_NOW + 60.0,
        last_probe_at_s=_NOW - 120.0,
    )
    gate = SingleRouteProbeGate()
    ingress = _DummyIngress()
    allowed, retry_after, granted = gate.evaluate(
        rec, pair, _NOW, cfg, ingress, quota_remaining_s=1200.0, respect_quota_signal=True
    )
    assert allowed is False
    assert granted is False
    assert retry_after == 1200
    assert gate.last_probe_at(pair) == 0.0


def test_first_to_fourth_429_cache_denies_and_penalizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    owner = PairHealthOwner(cfg, epoch=1)
    rt = _HarnessRuntime(owner, cfg, epoch=1)
    pair = PairKey(_MODEL, _PRIMARY)
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    cache.record_429(f"{_MODEL}@{_PRIMARY}", 125.2)

    penalty = ModelPenaltySQ()
    penalty.set_quota_expires_fn(cache.expires_at_cached)
    ingress = _DummyIngress()
    for step in range(4):
        rec, _ = owner.record_traffic_failure(pair, Outcome.FAIL_429, _NOW + step * 0.01, 1, retry_after_s=125.2)
        assert rec.state is HealthState.LIVE
        allowed, retry_after = _eval_pair(rt, pair, cache, ingress)
        assert allowed is False
        assert retry_after == math.ceil(125.2)

    status = penalty.status(rt, pair, _MODEL)  # type: ignore[arg-type]
    assert status["is_penalized"] is True
    assert float(status["penalized_until"]) > _NOW  # type: ignore[arg-type]
    assert status["penalized_until"] == pytest.approx(_NOW + 125.2, abs=1e-3)


def test_fail_429_ceiling_race_and_probe_deferral() -> None:
    cfg = _base_config()
    owner = PairHealthOwner(cfg, epoch=1)
    pair = PairKey(_MODEL, _PRIMARY)
    rec = _make_quarantined(owner, pair, _NOW, 1, final_outcome=Outcome.FAIL_429, retry_after_s=_HOLD_48H)
    assert rec.quarantine_until_s <= rec.quarantine_started_at_s + cfg.quarantine_ceiling_s
    assert rec.quota_hold_until_s >= _NOW + _HOLD_48H

    def _fire_other(offset: float) -> PairHealthRecord:
        updated, _ = owner.record_traffic_failure(pair, Outcome.FAIL_OTHER, _NOW + offset, 1)
        return updated

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_fire_other, (0.1, 0.2, 0.3, 0.4)))
    assert all(r.quota_hold_until_s >= _NOW + _HOLD_48H for r in results)
    assert pair not in owner.due_probes(_NOW + 120.0, 1)
    lease_rec, lease_eff = owner.acquire_probe(pair, _NOW + 120.0, 1, recovery_generation=rec.recovery_generation)
    assert lease_rec.state is HealthState.QUARANTINED
    assert lease_eff == ()
    assert owner.next_review_after_s(pair, _NOW) == math.ceil(_HOLD_48H)


def test_checkpoint_v3_round_trip_exact_11_fields(tmp_path: Path) -> None:
    pair = PairKey(_MODEL, _PRIMARY)
    rec = PairHealthRecord(
        pair=pair,
        state=HealthState.QUARANTINED,
        consecutive_failures=5,
        quarantine_started_at_s=_NOW,
        quarantine_until_s=_NOW + 900.0,
        quota_hold_until_s=_NOW + _HOLD_48H,
        last_outcome=Outcome.FAIL_429,
        last_detail="http_429",
        epoch=1,
        version=5,
    )
    raw_text, parsed = _encode_v3(rec)
    ckpt = tmp_path / "checkpoint.v3.json"
    ckpt.write_text(raw_text, encoding="utf-8")
    loaded = json.loads(ckpt.read_text(encoding="utf-8"))
    assert "quota_hold_until_s" not in raw_text
    assert parsed == loaded
    node = loaded["entries"] if "entries" in loaded else loaded["records"]
    entry = next(iter(node.values())) if isinstance(node, dict) else node[0]
    assert isinstance(entry, dict)
    assert len(entry) == 11
    assert "quota_hold_until_s" not in entry


def test_cold_start_hydration_suppresses_premature_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    pair = PairKey(_MODEL, _PRIMARY)
    cold_rec = PairHealthRecord(
        pair=pair,
        state=HealthState.QUARANTINED,
        consecutive_failures=5,
        quarantine_started_at_s=_NOW,
        quarantine_until_s=_NOW + 900.0,
        quota_hold_until_s=0.0,
        epoch=1,
    )
    owner = PairHealthOwner(cfg, epoch=1)
    owner.restore_records((cold_rec,))
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    cache.record_429(f"{_MODEL}@{_PRIMARY}", _HOLD_48H)

    owner.set_quota_expires_fn(cache.expires_at_cached)
    snap = owner.snapshot(pair)
    assert snap is not None and snap.quota_hold_until_s >= _NOW + _HOLD_48H - 1.0
    assert pair not in owner.due_probes(_NOW + 120.0, 1)
    assert owner.next_review_after_s(pair, _NOW) >= int(_HOLD_48H)


def test_extended_hold_persist_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    pair = PairKey(_MODEL, _PRIMARY)
    key = f"{_MODEL}@{_PRIMARY}"
    cache_path = tmp_path / "cooldowns.v2.json"
    cache = _QUOTA_CACHE_CLS(cache_path)
    cache.record_429(key, _HOLD_1H)

    owner = PairHealthOwner(cfg, epoch=1)
    owner.set_quota_expires_fn(cache.expires_at_cached)
    owner.set_persist_quota_hold_fn(cache.record_429)
    _make_quarantined(owner, pair, _NOW, 1, final_outcome=Outcome.FAIL_429, retry_after_s=_HOLD_48H)

    restarted_cache = _QUOTA_CACHE_CLS(cache_path)
    restarted_owner = PairHealthOwner(cfg, epoch=1)
    restarted_owner.restore_records(
        (PairHealthRecord(pair=pair, state=HealthState.QUARANTINED, quarantine_started_at_s=_NOW, quarantine_until_s=_NOW + 900.0, epoch=1),)
    )
    restarted_owner.set_quota_expires_fn(restarted_cache.expires_at_cached)
    rt = _HarnessRuntime(restarted_owner, cfg, epoch=1)
    allowed, retry_after = _eval_pair(rt, pair, restarted_cache, _DummyIngress())
    assert allowed is False
    assert retry_after == math.ceil(_HOLD_48H)


def test_out_of_order_cache_persist_preserves_48h(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    path = tmp_path / "cooldowns_ooo.v2.json"
    key = f"{_MODEL}@{_PRIMARY}"
    cache = _QUOTA_CACHE_CLS(path)
    cache.record_429(key, _HOLD_48H)
    cache.record_429(key, _HOLD_24H)
    reloaded = _QUOTA_CACHE_CLS(path)
    assert float(reloaded.remaining_seconds_cached(key, _NOW)) >= _HOLD_48H - 5.0


@pytest.mark.parametrize(
    ("record_rem", "cache_rem"),
    [
        (_HOLD_48H - 0.3, _HOLD_1H),
        (_HOLD_1H, _HOLD_48H - 0.3),
        (_HOLD_48H - 0.3, 0.0),
    ],
)
def test_divergence_matrix_48h_and_math_ceil(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_rem: float,
    cache_rem: float,
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    pair = PairKey(_MODEL, _PRIMARY)
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    if cache_rem > 0.0:
        cache.record_429(f"{_MODEL}@{_PRIMARY}", cache_rem)
    owner = PairHealthOwner(cfg, epoch=1)
    owner.restore_records(
        (PairHealthRecord(pair=pair, state=HealthState.QUARANTINED, quarantine_started_at_s=_NOW, quarantine_until_s=_NOW + 900.0, quota_hold_until_s=_NOW + record_rem, epoch=1),)
    )
    rt = _HarnessRuntime(owner, cfg, epoch=1)
    penalty = ModelPenaltySQ()
    penalty.set_quota_expires_fn(cache.expires_at_cached)

    allowed, retry_after = _eval_pair(rt, pair, cache, _DummyIngress())
    st = penalty.status(rt, pair, _MODEL)  # type: ignore[arg-type]
    assert allowed is False
    assert retry_after == math.ceil(_HOLD_48H - 0.3)
    assert st["is_penalized"] is True
    assert st["penalized_until"] == pytest.approx(_NOW + _HOLD_48H - 0.3, abs=1e-3)


def test_single_route_intentional_900s_vs_120s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config()
    pair = PairKey(_MODEL, _PRIMARY)
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    cache.record_429(f"{_MODEL}@{_PRIMARY}", 120.0)
    owner = PairHealthOwner(cfg, epoch=1)
    owner.restore_records(
        (PairHealthRecord(pair=pair, state=HealthState.QUARANTINED, quarantine_started_at_s=_NOW, quarantine_until_s=_NOW + 900.0, quota_hold_until_s=0.0, epoch=1),)
    )
    rt = _HarnessRuntime(owner, cfg, epoch=1)
    penalty = ModelPenaltySQ()
    penalty.set_quota_expires_fn(cache.expires_at_cached)

    st = penalty.status(rt, pair, _MODEL)  # type: ignore[arg-type]
    allowed, retry_after = _eval_pair(rt, pair, cache, _DummyIngress())
    assert st["remaining_cooldown"] == pytest.approx(900.0, abs=1e-3)
    assert allowed is False
    assert retry_after == 120


def test_kill_switch_restores_probes_and_recovers_via_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    cfg = _base_config(respect_quota_signal=True)
    pair = PairKey(_MODEL, _PRIMARY)
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns.v2.json")
    cache.record_429(f"{_MODEL}@{_PRIMARY}", _HOLD_48H)
    owner = PairHealthOwner(cfg, epoch=1)
    owner.set_quota_expires_fn(cache.expires_at_cached)
    rec = _make_quarantined(owner, pair, _NOW - 120.0, 1, final_outcome=Outcome.FAIL_429, retry_after_s=_HOLD_48H)
    rt = _HarnessRuntime(owner, cfg, epoch=1)
    penalty = ModelPenaltySQ()
    penalty.set_quota_expires_fn(cache.expires_at_cached)
    assert pair not in owner.due_probes(_NOW, 1)
    assert float(penalty.status(rt, pair, _MODEL)["penalized_until"]) > _NOW + 100_000.0  # type: ignore[arg-type]

    off_cfg = replace(cfg, respect_quota_signal=False)
    owner.update_config(off_cfg, 2, _NOW)
    rt.set_config(off_cfg, 2)
    assert pair in owner.due_probes(_NOW, 2)
    assert penalty.status(rt, pair, _MODEL)["penalized_until"] == pytest.approx(rec.quarantine_until_s, abs=1e-3)  # type: ignore[arg-type]
    assert rt.single_route_gate.evaluate(owner.snapshot(pair), pair, _NOW, off_cfg, _DummyIngress(), quota_remaining_s=_HOLD_48H, respect_quota_signal=False)[0] is True  # type: ignore[arg-type]

    probing, _ = owner.acquire_probe(pair, _NOW, 2, recovery_generation=rec.recovery_generation)
    assert probing.state is HealthState.PROBING
    recovered, _ = owner.apply_probe_result(
        ProbeResult(pair=pair, outcome=Outcome.SUCCESS, at_s=_NOW, epoch=2, detail="probe_ok"),
        recovery_generation=rec.recovery_generation,
    )
    assert recovered.state is HealthState.LIVE


def test_hot_path_ram_only_never_calls_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    key = f"{_MODEL}@{_PRIMARY}"
    cache = _QUOTA_CACHE_CLS(tmp_path / "cooldowns_ram.v2.json")
    cache.record_429(key, 600.0)

    def _forbid_load(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("hot-path lookup must not call _load")

    monkeypatch.setattr(_QUOTA_CACHE_CLS, "_load", _forbid_load)
    assert float(cache.expires_at_cached(key)) > _NOW
    assert float(cache.remaining_seconds_cached(key, _NOW)) > 0.0
