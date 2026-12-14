from __future__ import annotations

# Single-route protection configuration remains strict and restartless.

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_route_gate import _evaluate_pairs
from core.sq_single_route_gate import SingleRouteProbeGate
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey
from tests.sq_test_support import (
    SqPaths,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
)

KEY = "single_route_protection_enabled"
ALIASES = (
    "BRIDGE_SLIDING_QUARANTINE_SINGLE_ROUTE_PROTECTION_ENABLED",
    "BRIDGE_SQ_SINGLE_ROUTE_PROTECTION_ENABLED",
)

@dataclass(frozen=True)
class _Req:
    tag: str

def test_protection_defaults_off(sq_isolation: SqPaths) -> None:
    assert not sq_isolation.dynamic_config.exists()
    assert ConfigSnapshot().single_route_protection_enabled is False
    assert validate_policy_config().single_route_protection_enabled is False
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is False
    )

@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize("raw", ["true", "1", "yes", "on", "false", "0", "no", "off"])
def test_protection_env_bool(
    alias: str,
    raw: str,
    sq_isolation: SqPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del sq_isolation
    monkeypatch.setenv(alias, raw)
    expected = raw in ("true", "1", "yes", "on")
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is expected
    )

@pytest.mark.parametrize("key", [KEY, *ALIASES])
@pytest.mark.parametrize("value", [True, False])
def test_protection_flat_json(
    key: str, value: bool, sq_publish_config: Callable[[object], Path]
) -> None:
    sq_publish_config({key: value})
    assert (
        SlidingQuarantineConfigAdapter(0).current().single_route_protection_enabled
        is value
    )

@pytest.mark.parametrize("value", ["yes", 1])
@pytest.mark.parametrize("key", [KEY, *ALIASES, "nested"])
def test_protection_invalid_json_keeps_last_valid(
    value: object,
    key: str,
    sq_publish_config: Callable[[object], Path],
) -> None:
    sq_publish_config({"sliding_quarantine": {KEY: True, "enabled": True}})
    adapter = SlidingQuarantineConfigAdapter(0)
    before = adapter.current()
    assert before.single_route_protection_enabled is True
    with pytest.raises(PolicyValidationError, match=KEY):
        validate_policy_config({KEY: value})
    payload = {"sliding_quarantine": {KEY: value}} if key == "nested" else {key: value}
    sq_publish_config(payload)
    assert adapter.current() == before

def test_ttl_cache_uses_monotonic_across_wall_clock_rollback(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall, mono = [1000.0], [10.0]
    fake_time = SimpleNamespace(monotonic=lambda: mono[0], time=lambda: wall[0])
    monkeypatch.setattr("core.sq_config_adapter.time", fake_time)
    monkeypatch.setattr("core.sq_composition.time", fake_time)
    adapter = SlidingQuarantineConfigAdapter(0.5)
    rt = SlidingQuarantineRuntime(
        adapter, sq_isolation.quota_cache, sq_isolation.checkpoint
    )
    assert (adapter.current().enabled, rt.is_enabled()) == (False, False)
    sq_publish_config({"sliding_quarantine": {"enabled": True, KEY: True}})
    wall[0] = 1000.2
    mono[0] = 10.6
    assert (
        adapter.current().enabled,
        adapter.current().single_route_protection_enabled,
        rt.is_enabled(),
    ) == (True, True, True)

def test_equal_hashable_weakref_ingresses_do_not_share_grant() -> None:
    a, b = _Req("x"), _Req("x")
    gate = SingleRouteProbeGate()
    cfg = ConfigSnapshot(
        enabled=True,
        single_route_protection_enabled=True,
        probe_interval_s=300.0,
    )
    rec = PairHealthRecord(
        PairKey("m", "t"),
        HealthState.QUARANTINED,
        quarantine_started_at_s=1000.0,
        quarantine_until_s=1300.0,
    )
    assert (
        gate.evaluate(rec, rec.pair, 1300.0, cfg, a),
        gate.evaluate(rec, rec.pair, 1300.0, cfg, a),
        gate.evaluate(rec, rec.pair, 1300.0, cfg, b),
    ) == ((True, None, True), (True, None, False), (False, 300, False))

def test_multi_pair_evaluate_is_atomic_on_second_pair_deny(
    sq_isolation: SqPaths,
    sq_publish_config: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sq_publish_config(
        {
            "sliding_quarantine": {
                "enabled": True,
                KEY: True,
                "failure_threshold": 1,
                "quarantine_ttl_s": 300.0,
                "probe_interval_s": 300.0,
            }
        }
    )
    rt = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    agg, act = PairKey("m", "bridge"), PairKey("m", "t1")
    rt.record_outcome(agg, Outcome.FAIL_429, 100.0)
    rt.record_outcome(act, Outcome.FAIL_429, 250.0)
    monkeypatch.setattr(
        "core.sq_route_gate.time", SimpleNamespace(time=lambda: 400.0)
    )
    res = _evaluate_pairs(rt, "m", "t1", route_count=1, ingress=_Req("req"))
    agg_rec = rt.owner.snapshot(agg)
    assert agg_rec is not None
    assert (
        res,
        agg_rec.last_probe_at_s,
        rt.single_route_gate.last_probe_at(agg),
    ) == ((False, 150), 0.0, 0.0)
