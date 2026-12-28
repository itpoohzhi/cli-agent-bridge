"""Регрессионные тесты по 7 блокирующим замечаниям Совета r1 (квоты и SQ)."""

from __future__ import annotations

import math
import time
from dataclasses import replace
from pathlib import Path
from threading import RLock
from typing import Any, cast

import core.sq_composition as sq_composition
import pytest
from core.model_penalty_sq import ModelPenaltySQ
from core.quota_reset_date import parse_date_reset_seconds
from core.refusal_policy import SQGateRefusal
from core.sq_cache_lock import CacheLockError
from core.sq_health_owner import PairHealthOwner
from core.sq_legacy_quota import QuotaCircuitBreakerCache
from core.sq_policy import validate_policy_config
from core.sq_route_gate import _evaluate_pairs, sq_disabled_quota_allowed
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
_YEAR_S = 365.0 * 86400.0
_MODEL = "claude-haiku-5-5"
_PRIMARY = "claude-p"
_SIBLING = "opencode-go-claude"
_KEY = f"{_MODEL}@{_PRIMARY}"


class _EpochOwner:
    """Минимальный держатель эпохи runtime."""

    def __init__(self, epoch: int = 1) -> None:
        self.epoch = epoch


class _HarnessRuntime:
    """Лёгкая обёртка вокруг реального PairHealthOwner."""

    def __init__(self, owner: PairHealthOwner, config: ConfigSnapshot, epoch: int = 1) -> None:
        self._lock = RLock()
        self._config = config
        self.owner = owner
        self.epoch_owner = _EpochOwner(epoch)
        self.effects: Any = None
        self._restored = True
        self.reload_error: BaseException | None = None
        self.calls: list[tuple[PairKey, Outcome, float | None]] = []

    def _reload(self, now: float) -> bool:
        _ = now
        if self.reload_error is not None:
            raise self.reload_error
        return True

    def _effects(self, effects: tuple[object, ...], now: float) -> None:
        _ = (effects, now)

    def decide_route(self, model_id: str, transport_id: str) -> Decision:
        return self.owner.decide(PairKey(model_id, transport_id), time.time(), self.epoch_owner.epoch)

    def record_outcome(self, pair: PairKey, outcome: Outcome, retry_after_s: float | None = None) -> None:
        self.calls.append((pair, outcome, retry_after_s))
        if outcome is Outcome.SUCCESS:
            self.owner.record_traffic_success(pair, time.time(), self.epoch_owner.epoch)
        else:
            self.owner.record_traffic_failure(pair, outcome, time.time(), self.epoch_owner.epoch, retry_after_s=retry_after_s)


class _FakeHandler:
    """Заглушка HTTP-обработчика для проверки sq_disabled_quota_allowed."""

    def __init__(self, transport_attempt: object | None) -> None:
        self._transport_attempt = transport_attempt
        self.close_connection = False
        self.reject_calls: list[tuple[tuple[object, ...], dict[str, str] | None]] = []
        self.send_calls: list[tuple[tuple[object, ...], dict[str, str] | None]] = []

    def _reject(self, *args: object, extra_headers: dict[str, str] | None = None) -> None:
        self.reject_calls.append((args, extra_headers))

    def _send(self, *args: object, extra_headers: dict[str, str] | None = None) -> None:
        self.send_calls.append((args, extra_headers))


class _FakeHost:
    def __init__(self, cache: QuotaCircuitBreakerCache) -> None:
        self._QUOTA_CB_CACHE = cache


class _FakeRoute:
    def __init__(self, cache: QuotaCircuitBreakerCache, handler: _FakeHandler) -> None:
        self.host = _FakeHost(cache)
        self.handler = handler
        self.model_id = _MODEL
        self.model_len = 42


class _DisabledRuntime:
    def is_enabled(self) -> bool:
        return False


def _base_config(*, respect_quota_signal: bool = True, single_route: bool = True) -> ConfigSnapshot:
    base = validate_policy_config(None)
    return replace(
        base,
        enabled=True,
        probe_interval_s=60.0,
        quarantine_ttl_s=180.0,
        respect_quota_signal=respect_quota_signal,
        single_route_protection_enabled=single_route,
    )


def _prime_four_failures(owner: PairHealthOwner, pair: PairKey, at_s: float, epoch: int = 1) -> None:
    for step in range(4):
        owner.record_traffic_failure(pair, Outcome.FAIL_OTHER, at_s - 4.0 + step, epoch)


def _make_quarantined(owner: PairHealthOwner, pair: PairKey, at_s: float, epoch: int = 1) -> PairHealthRecord:
    _prime_four_failures(owner, pair, at_s, epoch)
    rec, _ = owner.record_traffic_failure(pair, Outcome.FAIL_OTHER, at_s, epoch)
    assert rec.state is HealthState.QUARANTINED
    return rec


def test_s3_f001_parse_date_reset_seconds_non_ascii_safe() -> None:
    non_ascii = (
        "resets \u017fep 30",
        "resets \u0410pr 15",
        "resets D\u0435c 30",
        "resets J\u0131n 5",
        "resets \uff24\uff45\uff43 30",
        "resets Dec 3\uff10",
        "re\u017fets Dec 30",
        "resets De\u0301c 30",
    )
    for text in non_ascii:
        assert parse_date_reset_seconds(text, _NOW, cooldown_max_s=_YEAR_S) == []
    mixed = "; ".join((*non_ascii, "resets Dec 30, 2pm (UTC)"))
    parsed = parse_date_reset_seconds(mixed, _NOW, cooldown_max_s=_YEAR_S)
    assert len(parsed) == 1
    assert math.isfinite(parsed[0]) and parsed[0] > 0.0


def test_s1_f001_persist_oserror_keeps_quarantine_and_effects() -> None:
    owner = PairHealthOwner(_base_config(), epoch=1)
    calls: list[str] = []

    def _fail_persist(key: str, ttl: float) -> None:
        _ = ttl
        calls.append(key)
        raise OSError("disk full")

    owner.set_persist_quota_hold_fn(_fail_persist)
    p1 = PairKey(_MODEL, _PRIMARY)
    _prime_four_failures(owner, p1, _NOW)
    upd1, eff1 = owner.record_traffic_failure(p1, Outcome.FAIL_429, _NOW, 1, retry_after_s=3600.0)
    assert calls == [_KEY]
    assert upd1.state is HealthState.QUARANTINED
    assert len(eff1) > 0

    p2 = PairKey(_MODEL, _SIBLING)
    rec2 = _make_quarantined(owner, p2, _NOW - 120.0)
    probing, _ = owner.acquire_probe(p2, _NOW, 1, recovery_generation=rec2.recovery_generation)
    assert probing.state is HealthState.PROBING
    calls.clear()
    upd2, eff2 = owner.apply_probe_result(
        ProbeResult(pair=p2, epoch=1, outcome=Outcome.FAIL_429, at_s=_NOW, retry_after_s=3600.0),
        recovery_generation=probing.recovery_generation,
    )
    assert calls == [f"{_MODEL}@{_SIBLING}"]
    assert upd2.state is HealthState.QUARANTINED
    assert len(eff2) > 0


def test_s3_f002_exact_abs_deadline_and_persist_signature_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW + 25.0)
    cache_path = tmp_path / "cooldowns.v2.json"
    abs_deadline = _NOW + 3600.0
    cache = QuotaCircuitBreakerCache(cache_path)
    cache.record_429(_KEY, 10.0, expires_at=abs_deadline)
    assert cache.expires_at_cached(_KEY, _NOW) == abs_deadline
    reloaded = QuotaCircuitBreakerCache(cache_path)
    assert reloaded.expires_at_cached(_KEY, _NOW + 25.0) == abs_deadline

    pair = PairKey(_MODEL, _PRIMARY)
    exp_calls: list[tuple[str, float, float | None]] = []

    def _cb_exp(key: str, ttl: float, *, expires_at: float | None = None) -> None:
        exp_calls.append((key, ttl, expires_at))

    owner1 = PairHealthOwner(_base_config(), epoch=1)
    owner1.set_persist_quota_hold_fn(_cb_exp)
    _prime_four_failures(owner1, pair, _NOW)
    upd1, _ = owner1.record_traffic_failure(pair, Outcome.FAIL_429, _NOW, 1, retry_after_s=3600.0)
    assert len(exp_calls) == 1
    assert exp_calls[0][0] == _KEY
    assert exp_calls[0][2] == upd1.quota_hold_until_s
    assert exp_calls[0][1] == pytest.approx(max(0.0, upd1.quota_hold_until_s - (_NOW + 25.0)), abs=1e-3)

    two_calls: list[tuple[str, float]] = []

    def _cb_two(key: str, ttl: float) -> None:
        two_calls.append((key, ttl))

    owner2 = PairHealthOwner(_base_config(), epoch=1)
    owner2.set_persist_quota_hold_fn(_cb_two)
    _prime_four_failures(owner2, pair, _NOW)
    upd2, _ = owner2.record_traffic_failure(pair, Outcome.FAIL_429, _NOW, 1, retry_after_s=3600.0)
    assert len(two_calls) == 1
    assert two_calls[0][0] == _KEY
    assert two_calls[0][1] == pytest.approx(max(0.0, upd2.quota_hold_until_s - (_NOW + 25.0)), abs=1e-3)


@pytest.mark.parametrize(
    ("entry", "expected_active"),
    [
        ({"expires_at": _NOW + 600.0, "reason": "quarantine_v2"}, False),
        ({"expires_at": _NOW + 600.0, "reason": "sliding_quarantine"}, False),
        (
            {
                "expires_at": _NOW + 600.0,
                "reason": "429_quota",
                "mirror_boot_id": "boot-1",
                "mirror_epoch": 1,
                "mirror_version": 2,
            },
            False,
        ),
        ({"expires_at": _NOW + 600.0, "reason": "quota"}, True),
        ({"expires_at": _NOW + 600.0, "reason": "429_quota"}, True),
    ],
)
def test_s3_f003_cached_lookup_excludes_sq_owned_records(
    tmp_path: Path, entry: dict[str, object], expected_active: bool
) -> None:
    cache = QuotaCircuitBreakerCache(tmp_path / "cooldowns.v2.json")
    cache.entries[_KEY] = dict(entry)
    if expected_active:
        assert cache.expires_at_cached(_KEY, _NOW) == _NOW + 600.0
        assert cache.remaining_seconds_cached(_KEY, _NOW) == pytest.approx(600.0, abs=1e-3)
    else:
        assert cache.expires_at_cached(_KEY, _NOW) == 0.0
        assert cache.remaining_seconds_cached(_KEY, _NOW) == 0.0


def test_s3_f004_warm_live_fallback_respects_scoped_quota_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    pair = PairKey(_MODEL, _PRIMARY)
    cache = QuotaCircuitBreakerCache(tmp_path / "cooldowns.v2.json")
    cache.record_429(_KEY, 125.2)

    cfg_on = _base_config(respect_quota_signal=True)
    owner_on = PairHealthOwner(cfg_on, epoch=1)
    owner_on.restore_records((PairHealthRecord(pair=pair, state=HealthState.LIVE, epoch=1),))
    rt_on = _HarnessRuntime(owner_on, cfg_on, epoch=1)
    rt_on.reload_error = CacheLockError("checkpoint read failed")
    allowed, retry_after = _evaluate_pairs(cast(Any, rt_on), _MODEL, _PRIMARY, route_count=1, quota_cache=cache)
    assert (allowed, retry_after) == (False, math.ceil(125.2))

    cfg_off = _base_config(respect_quota_signal=False)
    owner_off = PairHealthOwner(cfg_off, epoch=1)
    owner_off.restore_records((PairHealthRecord(pair=pair, state=HealthState.LIVE, epoch=1),))
    rt_off = _HarnessRuntime(owner_off, cfg_off, epoch=1)
    rt_off.reload_error = CacheLockError("checkpoint read failed")
    assert _evaluate_pairs(cast(Any, rt_off), _MODEL, _PRIMARY, route_count=1, quota_cache=cache) == (True, None)


def test_consensus_sq_disabled_quota_allowed_defer_and_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    monkeypatch.setattr(sq_composition, "get_runtime", lambda: _DisabledRuntime())
    cache = QuotaCircuitBreakerCache(tmp_path / "cooldowns.v2.json")
    cache.record_429(_KEY, 120.0)

    deferred_handler = _FakeHandler(transport_attempt=object())
    with pytest.raises(SQGateRefusal) as exc_info:
        sq_disabled_quota_allowed(cast(Any, _FakeRoute(cache, deferred_handler)), _PRIMARY)
    assert dict(exc_info.value.response_headers)["Retry-After"] == "120"
    assert deferred_handler.reject_calls == []
    assert deferred_handler.send_calls == []
    assert deferred_handler.close_connection is False

    direct_handler = _FakeHandler(transport_attempt=None)
    assert sq_disabled_quota_allowed(cast(Any, _FakeRoute(cache, direct_handler)), _PRIMARY) is False
    assert len(direct_handler.reject_calls) == 1
    assert direct_handler.reject_calls[0][1] == {"Retry-After": "120"}
    assert direct_handler.send_calls == []
    assert direct_handler.close_connection is False


def test_s3_f006_record_failure_skips_quota_expiry_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "time", lambda: _NOW)
    pair = PairKey(_MODEL, _PRIMARY)
    cfg = _base_config(respect_quota_signal=False)
    rt = _HarnessRuntime(PairHealthOwner(cfg, epoch=1), cfg, epoch=1)
    penalty = ModelPenaltySQ()
    quota_calls: list[str] = []

    def _quota_exp(key: str) -> float:
        quota_calls.append(key)
        return _NOW + 3600.0

    penalty.set_quota_expires_fn(_quota_exp)
    penalty.record_failure(cast(Any, rt), pair, None, error_reason="http 429 quota")
    penalty.record_failure(cast(Any, rt), pair, 90.0, error_reason="http 429 quota")
    assert rt.calls == [
        (pair, Outcome.FAIL_429, None),
        (pair, Outcome.FAIL_429, 90.0),
    ]
    assert quota_calls == []
