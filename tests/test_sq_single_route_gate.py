"""Каденс single-route проб при `probe_interval_s=60.0` и `quarantine_ttl_s=300.0` (Gate 15)."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from core.sq_policy import DEFAULT_PROBE_INTERVAL_S, validate_policy_config
from core.sq_single_route_gate import SingleRouteProbeGate
from core.sq_types import ConfigSnapshot, HealthState, PairKey

_BUDGET = Path(__file__).resolve().parents[1] / "deploy" / "sq-probe-budget.dynamic_config.json"
_START_S = 1000.0
_PAIR = PairKey("m1", "t1")


class _Ingress:
    """Слабо ссылаемый ingress (у `object()` нет `__weakref__`)."""


@dataclass(frozen=True)
class _Record:
    quarantine_started_at_s: float = _START_S
    quarantine_until_s: float = _START_S + 300.0
    last_probe_at_s: float = 0.0
    last_detail: str = ""
    state: HealthState = HealthState.QUARANTINED


def _budget() -> dict[str, float]:
    return json.loads(_BUDGET.read_text(encoding="utf-8"))


def _config() -> ConfigSnapshot:
    data = _budget()
    return validate_policy_config({
        "probe_interval_s": data["BRIDGE_SLIDING_QUARANTINE_PROBE_INTERVAL_S"],
        "probe_deadline_s": data["BRIDGE_SQ_PROBE_DEADLINE_S"],
        "quarantine_ttl_s": 300.0,
        "single_route_protection_enabled": True,
    })


def test_budget_gate15_interval_exceeds_deadline_and_join_timeout() -> None:
    config = _config()
    assert config.probe_interval_s == 60.0
    assert config.probe_deadline_s == 45.0
    assert config.ticker_join_timeout_s == 47.0
    assert config.probe_interval_s > config.probe_deadline_s
    assert config.probe_interval_s > config.ticker_join_timeout_s
    assert DEFAULT_PROBE_INTERVAL_S == 300.0  # библиотечный дефолт не меняется


def test_probe_windows_open_at_most_once_per_60s_within_ttl() -> None:
    config, gate, ingress_ids = _config(), SingleRouteProbeGate(), []
    granted: list[float] = []
    max_retry_after = 0
    for offset in range(0, 300):
        now = _START_S + offset
        record = _Record(last_probe_at_s=gate.last_probe_at(_PAIR))
        ingress = _Ingress()
        ingress_ids.append(ingress)  # жизнь ingress до конца цикла
        allowed, retry_after, was_granted = gate.evaluate(record, _PAIR, now, config, ingress)
        if was_granted:
            assert allowed
            granted.append(float(offset))
        elif retry_after is not None:
            max_retry_after = max(max_retry_after, retry_after)
    assert granted == [60.0, 120.0, 180.0, 240.0]
    assert 1 <= max_retry_after <= 60
    assert len(granted) <= math.ceil(300.0 / config.probe_interval_s) - 1


def test_default_interval_keeps_300s_window() -> None:
    config = ConfigSnapshot(quarantine_ttl_s=300.0, single_route_protection_enabled=True)
    gate, ingress = SingleRouteProbeGate(), _Ingress()
    allowed, retry_after, granted = gate.evaluate(_Record(), _PAIR, _START_S + 60.0, config, ingress)
    assert (allowed, granted) == (False, False)
    assert retry_after is not None and 60 < retry_after <= 300
