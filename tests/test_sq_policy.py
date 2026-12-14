from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, cast

import pytest

from core.http_post_routing import PostRoute, selected_route_allowed
from core.sq_checkpoint import CheckpointEnvelope, decode_checkpoint, encode_checkpoint
from core.sq_checkpoint_codec import (
    CheckpointEntry, export_checkpoint_v2, validate_envelope,
)
from core.sq_episode_policy import compute_review_after_s, is_probe_due
from core.sq_route_gate import aggregate_route_allowed
from core.sq_transition import (
    EventKind, OutcomeSample, PairHealthRecord, TransitionEvent, transition,
)
from core.sq_types import ConfigSnapshot, EffectKind, HealthState, Outcome, PairKey
from tests.sq_test_support import (
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)
from tests.test_sq_routing import (
    MODEL,
    Handler,
    SqEnv,
    ingress,
    resolved,
    sq_config,
    sq_env as sq_env,
)

@pytest.mark.parametrize("transport", ["agy", "bridge"])
def test_single_route_default_still_denies(
    sq_env: SqEnv, transport: str
) -> None:
    route = resolved()
    sq_env.runtime.record_outcome(PairKey(MODEL, transport), Outcome.FAIL_503)
    before = sq_env.runtime.owner.snapshots()
    assert aggregate_route_allowed(route, MODEL) is (transport != "bridge")
    assert not selected_route_allowed(route)
    assert all(
        t[:2] == (503, "model_penalized")
        for t in cast(Handler, route.handler).terminals
    )
    assert sq_env.runtime.owner.snapshots() == before

@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({}, 0),
        ({"backend": "catalog-a"}, 1),
        ({"routing": {"routes": []}}, 1),
        ({"routing": {"routes": [None, {}, {"backend": " "}, {"backend": 1}]}}, 1),
        (
            {
                "routing": {
                    "routes": [
                        {"backend": "catalog-a"},
                        {"backend": "catalog-a"},
                        {"backend": "catalog-b", "weight": 0},
                        {"backend": "catalog-c", "weight": -1},
                    ]
                }
            },
            1,
        ),
        (
            {
                "routing": {
                    "routes": [
                        {"backend": "catalog-a", "weight": 0.5},
                        {"backend": "catalog-b", "weight": 1},
                    ]
                }
            },
            2,
        ),
    ],
)
def test_available_route_count(model: dict[str, Any], expected: int) -> None:
    from core.sq_route_gate import _available_route_count

    route = PostRoute(ingress(), {}, MODEL, MODEL, len(MODEL), model)
    assert _available_route_count(route) == expected

def _assert_reconciled_records(
    sq_env: SqEnv,
    pairs: tuple[PairKey, PairKey],
    prev_detail: str | None,
    expected_until: float,
    aggregate_expired: bool,
) -> float:
    aggregate, actual = pairs
    agg_rec = sq_env.runtime.owner.snapshot(aggregate)
    act_rec = sq_env.runtime.owner.snapshot(actual)
    assert agg_rec is not None
    assert act_rec is not None
    assert (
        agg_rec.state.value,
        act_rec.state.value,
        act_rec.last_detail,
    ) == ("QUARANTINED", "QUARANTINED", "quarantine_expired")
    max_probe = max(agg_rec.last_probe_at_s, act_rec.last_probe_at_s)
    if aggregate_expired:
        assert agg_rec.last_detail == "quarantine_expired"
        return max_probe
    assert agg_rec.last_detail != "quarantine_expired"
    assert (agg_rec.last_detail, agg_rec.quarantine_until_s) == (
        prev_detail,
        expected_until,
    )
    return max_probe

@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("aggregate_expired", [False, True])
def test_protection_reconciles_all_expired_pairs(
    sq_env: SqEnv,
    protected: bool,
    aggregate_expired: bool,
) -> None:
    route = resolved()
    sq_env.publish({"sliding_quarantine": sq_config(protected)})
    now = sq_env.clock()
    aggregate, actual = PairKey(MODEL, "bridge"), PairKey(MODEL, "agy")
    sq_env.runtime.record_outcome(actual, Outcome.FAIL_503, now_s=now)
    ttl = sq_env.runtime.config_adapter.current().quarantine_ttl_s
    agg_fail_at = now if aggregate_expired else now + ttl
    sq_env.runtime.record_outcome(aggregate, Outcome.FAIL_503, now_s=agg_fail_at)
    prev_agg = sq_env.runtime.owner.snapshot(aggregate)
    assert prev_agg is not None
    sq_env.clock.advance(ttl + 1)
    allowed = bool(protected and aggregate_expired)
    assert selected_route_allowed(route) is allowed
    max_probe = _assert_reconciled_records(
        sq_env,
        (aggregate, actual),
        prev_agg.last_detail,
        now + 2 * ttl,
        aggregate_expired,
    )
    if allowed:
        assert max_probe > 0.0

def test_episode_started_at_zero_keeps_ceiling_and_started_at() -> None:
    cfg = ConfigSnapshot(
        enabled=True,
        failure_threshold=5,
        quarantine_ttl_s=300.0,
        probe_interval_s=300.0,
    )
    rec = PairHealthRecord(PairKey("m", "t"), HealthState.LIVE)
    fail_zero = TransitionEvent(
        EventKind.TRAFFIC_FAILURE, at_s=0.0, outcome=Outcome.FAIL_503
    )
    for _ in range(5):
        rec, _ = transition(rec, fail_zero, cfg)
    assert (
        rec.state,
        rec.quarantine_started_at_s,
        rec.quarantine_until_s,
    ) == (HealthState.QUARANTINED, 0.0, 300.0)
    for step_s in (300.0, 600.0, 900.0, 1200.0, 1500.0, 1800.0):
        rec, _ = transition(
            rec,
            TransitionEvent(
                EventKind.TRAFFIC_FAILURE, at_s=step_s, outcome=Outcome.FAIL_503
            ),
            cfg,
        )
        assert (
            rec.state,
            rec.quarantine_started_at_s,
            rec.quarantine_until_s <= 1500.0,
        ) == (HealthState.QUARANTINED, 0.0, True)

def test_reset_clears_last_probe_and_second_episode_waits_probe_interval() -> None:
    cfg = ConfigSnapshot(
        enabled=True, failure_threshold=1, quarantine_ttl_s=300.0, probe_interval_s=300.0
    )
    pair = PairKey("m", "t")
    rec, _ = transition(
        PairHealthRecord(pair, HealthState.LIVE),
        TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s=900.0, outcome=Outcome.FAIL_503),
        cfg,
    )
    probing = replace(rec, state=HealthState.PROBING, last_probe_at_s=1000.0)
    live, _ = transition(
        probing,
        TransitionEvent(EventKind.PROBE_RESULT, at_s=1000.0, outcome=Outcome.SUCCESS),
        cfg,
    )
    ep2, _ = transition(
        live,
        TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s=1100.0, outcome=Outcome.FAIL_503),
        cfg,
    )
    _, eff_1300 = transition(ep2, TransitionEvent(EventKind.PROBE_DUE, at_s=1300.0), cfg)
    _, eff_1399 = transition(ep2, TransitionEvent(EventKind.PROBE_DUE, at_s=1399.0), cfg)
    _, eff_1400 = transition(ep2, TransitionEvent(EventKind.PROBE_DUE, at_s=1400.0), cfg)
    stale = PairHealthRecord(
        pair, HealthState.QUARANTINED, quarantine_started_at_s=500.0,
        quarantine_until_s=800.0, last_probe_at_s=100.0,
    )
    assert (
        live.state, live.last_probe_at_s, eff_1300, eff_1399,
        EffectKind.SCHEDULE_PROBE in tuple(e.kind for e in eff_1400),
        is_probe_due(stale, 500.0, cfg),
    ) == (HealthState.LIVE, 0.0, (), (), True, False)

@pytest.mark.parametrize(
    ("started_at", "until_s", "now_s", "expected_due", "expected_delay"),
    [
        (100.0, 1600.0, 200.0, False, 200),
        (100.0, 1600.0, 400.0, True, 1),
        (0.0, 1500.0, 100.0, False, 200),
        (0.0, 1500.0, 300.0, True, 1),
    ],
)
def test_review_after_matches_next_probe_window_when_retry_after_exceeds_interval(
    started_at: float,
    until_s: float,
    now_s: float,
    expected_due: bool,
    expected_delay: int,
) -> None:
    cfg = ConfigSnapshot(
        enabled=True, failure_threshold=5, quarantine_ttl_s=300.0, probe_interval_s=300.0
    )
    rec = PairHealthRecord(
        PairKey("m", "t"),
        HealthState.QUARANTINED,
        quarantine_started_at_s=started_at,
        quarantine_until_s=until_s,
        last_probe_at_s=0.0,
    )
    assert (
        is_probe_due(rec, now_s, cfg),
        compute_review_after_s((rec,), now_s, cfg),
    ) == (expected_due, expected_delay)

def test_checkpoint_v3_normalizes_started_zero_and_saved_at_zero_within_ceiling(
) -> None:
    cfg = ConfigSnapshot(enabled=True, failure_threshold=5, quarantine_ttl_s=300.0)
    entry = CheckpointEntry(
        pair=PairKey("m", "t"), state=HealthState.QUARANTINED,
        consecutive_failures=1, quarantine_until_s=400.0, last_probe_at_s=0.0,
        epoch=1, version=1, samples=(), quarantine_started_at_s=100.0,
    )
    env = CheckpointEnvelope(boot_id="b1", epoch=1, saved_at_s=1000.0, records=(entry,))
    base = encode_checkpoint(env, cfg)
    raw1, raw2 = json.loads(base), json.loads(base)
    raw1["records"][0].update(quarantine_started_at_s=0.0, quarantine_until_s=2000.0)
    raw2["saved_at_s"] = 0.0
    raw2["records"][0].update(quarantine_started_at_s=0.0, quarantine_until_s=4000.0)
    r1 = decode_checkpoint(
        encode_checkpoint(validate_envelope(raw1, cfg, 1000.0), cfg), cfg, 1000.0
    ).records[0]
    r2 = decode_checkpoint(
        encode_checkpoint(validate_envelope(raw2, cfg, 1000.0), cfg), cfg, 1000.0
    ).records[0]
    assert (
        0.0 <= r1.quarantine_started_at_s <= 1000.0,
        r1.quarantine_until_s - r1.quarantine_started_at_s <= cfg.quarantine_ceiling_s,
        r2.quarantine_started_at_s,
        r2.quarantine_until_s <= cfg.quarantine_ceiling_s,
    ) == (True, True, 0.0, True)

def test_export_checkpoint_v2_drops_fail_terminal_for_legacy_decoder() -> None:
    cfg = ConfigSnapshot(enabled=True, failure_threshold=5, quarantine_ttl_s=300.0)
    samples = (
        OutcomeSample(90.0, Outcome.SUCCESS),
        OutcomeSample(95.0, Outcome.FAIL_TERMINAL),
        OutcomeSample(100.0, Outcome.FAIL_429),
    )
    entry = CheckpointEntry(
        pair=PairKey("m", "t"), state=HealthState.QUARANTINED,
        consecutive_failures=1, quarantine_until_s=395.0, last_probe_at_s=0.0,
        epoch=1, version=1, samples=samples, quarantine_started_at_s=95.0,
    )
    env = CheckpointEnvelope(boot_id="b1", epoch=1, saved_at_s=100.0, records=(entry,))
    raw = export_checkpoint_v2(env, cfg)
    data = json.loads(raw)
    decoded = decode_checkpoint(raw, cfg, 100.0).records[0]
    assert (
        all(s["outcome"] != "fail_terminal" for s in data["records"][0]["samples"]),
        decoded.state,
        decoded.samples,
    ) == (
        True, HealthState.QUARANTINED,
        (OutcomeSample(90.0, Outcome.SUCCESS), OutcomeSample(100.0, Outcome.FAIL_429)),
    )
