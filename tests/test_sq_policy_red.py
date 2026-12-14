from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import core.sq_checkpoint_codec as sq_checkpoint_codec
import core.sq_composition as sq_composition
from core.http_post_routing import PostRequestContext, PostRoute, resolve_post_route
from core.route_attempts import RouteRefusal
from core.sq_checkpoint import HealthCheckpointStore
from core.sq_composition import SlidingQuarantineConfigAdapter, SlidingQuarantineRuntime
from core.sq_outcome_classify import classify_sq_outcome
from core.sq_probe_contract import ProbeTarget
from core.sq_probe_http import _http_outcome, execute_probe_request
from core.sq_route_gate import aggregate_route_allowed, selected_pair_allowed
from core.sq_transition import PairHealthRecord
from core.sq_types import ConfigSnapshot, HealthState, Outcome, PairKey, ProbeResult
from tests.sq_test_support import FakeClock, SqPaths
from tests.sq_test_support import sq_isolation as sq_isolation
from tests.sq_test_support import sq_publish_config as sq_publish_config

class _StubProbe:
    def __init__(self, outcome: Outcome) -> None:
        self.outcome = outcome

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        return ProbeResult(target.pair, target.epoch, self.outcome, now_s)

def _runtime(
    paths: SqPaths,
    publish: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object] | None = None,
) -> tuple[SlidingQuarantineRuntime, FakeClock]:
    cfg = {
        "enabled": True,
        "failure_threshold": 1,
        "quarantine_ttl_s": 300.0,
        "probe_interval_s": 300.0,
        "tick_interval_s": 1000.0,
        **(overrides or {}),
    }
    publish({"sliding_quarantine": cfg})
    rt = SlidingQuarantineRuntime(SlidingQuarantineConfigAdapter(stat_ttl_s=0), paths.quota_cache, paths.checkpoint)
    clock = FakeClock(1000.0)
    monkeypatch.setattr(time, "time", clock)
    return rt, clock

def _must_snapshot(rt: SlidingQuarantineRuntime, pair: PairKey) -> PairHealthRecord:
    snapshot = rt.owner.snapshot(pair)
    assert snapshot is not None
    return snapshot

def _record(
    rt: SlidingQuarantineRuntime, pair: PairKey, outcome: Outcome, now_s: float, retry: float | None = None
) -> PairHealthRecord:
    if retry is None:
        rt.record_outcome(pair, outcome, now_s=now_s)
    else:
        rt.record_outcome(pair, outcome, now_s=now_s, retry_after_s=retry)
    snapshot = _must_snapshot(rt, pair)
    return snapshot

def _assert_route(runtime: SlidingQuarantineRuntime, now_s: float, allowed: bool, state: HealthState) -> None:
    decision = runtime.decide_route("m", "mock", now_s)
    assert decision.allow is allowed
    assert decision.state is state

class _Handler:
    def __init__(self) -> None:
        self.path = "/v1/chat/completions"
        self.headers: dict[str, str] = {}
        self.terminals: list[tuple[int, str, str, str, int]] = []
        self.terminal_headers: list[dict[str, str] | None] = []

    def _reject(self, status: int, kind: str, *rest: Any, extra_headers: dict[str, str] | None = None) -> None:
        headers = extra_headers or {}
        try:
            retry_after = int(headers.get("Retry-After", "0"))
        except ValueError:
            retry_after = 0
        self.terminals.append((status, kind, str(rest), "", retry_after))
        self.terminal_headers.append(extra_headers)

    def _telemetry_meta(self, **_f: Any) -> dict[str, Any]:
        return {}

def _try_route(model_id: str) -> tuple[PostRoute | None, _Handler]:
    backend = SimpleNamespace(id="bridge", owned_by="owner")
    model_cfg = {"backend": "catalog-a", "owned_by": "owner"}
    host = SimpleNamespace(
        BACKENDS={"catalog-a": backend}, FLEET={"models": {model_id: model_cfg}},
        PROVIDER_SCOPES={}, INTERNAL_MODEL_IDS=(), _auth_ok=lambda _h: True,
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _m: False),
        flag_enabled=lambda _f: False, _resolve_model_alias=lambda _m, _models: (model_id, None),
        _get_published_models=lambda: {model_id: (backend, model_cfg)}, _quarantine_denial=lambda *_a: None,
    )
    handler = _Handler()
    ctx = PostRequestContext(cast(Any, handler), cast(Any, host))
    ctx.prepare_route(b"{}", {"model": model_id})
    return resolve_post_route(ctx), handler

def _route(model_id: str) -> tuple[PostRoute, _Handler]:
    route, handler = _try_route(model_id)
    assert route is not None
    return route, handler

def _assert_rejected(route: PostRoute | None, handler: _Handler, require_retry: bool = True) -> None:
    if route is not None:
        assert selected_pair_allowed(route) is False
    else:
        assert handler.terminals
    assert handler.terminals[-1][0] == 503
    if require_retry:
        headers = handler.terminal_headers[-1]
        assert headers is not None
        assert float(headers.get("Retry-After", "0")) >= 1

def _v2(saved_at_s: float) -> dict[str, object]:
    return {
        "schema_version": 2, "boot_id": "b1", "epoch": 1, "saved_at_s": saved_at_s,
        "records": [{
            "pair": {"model_id": "m", "transport_id": "mock"}, "state": "QUARANTINED",
            "consecutive_failures": 5, "quarantine_until_s": 5000.0, "last_probe_at_s": 0.0,
            "epoch": 1, "version": 1, "samples": [], "window_incomplete_until_s": 0.0, "recovery_generation": 0,
        }],
    }

def _assert_post_ceiling(runtime: SlidingQuarantineRuntime, pair: PairKey, probe: _StubProbe) -> None:
    _assert_route(runtime, 1650.0, False, HealthState.QUARANTINED)
    triggered = runtime.tick(1650.0)
    snapshot = _must_snapshot(runtime, pair)
    assert (triggered, snapshot.quarantine_until_s, snapshot.state) == (1, 1600.0, HealthState.QUARANTINED)
    triggered = runtime.tick(1655.0)
    _ = _must_snapshot(runtime, pair)
    assert triggered == 0
    probe.outcome = Outcome.SUCCESS
    triggered = runtime.tick(1951.0)
    _ = _must_snapshot(runtime, pair)
    assert triggered == 1
    _assert_route(runtime, 1952.0, True, HealthState.LIVE)

def test_ceiling_caps_extension_and_keeps_auto_probing(sq_isolation, sq_publish_config, monkeypatch) -> None:
    assert getattr(ConfigSnapshot(), "quarantine_ceiling_s", None) == 1500.0
    dynamic = ConfigSnapshot(quarantine_ttl_s=100.0, failure_threshold=4)
    assert getattr(dynamic, "quarantine_ceiling_s", None) == 400.0
    runtime, _ = _runtime(sq_isolation, sq_publish_config, monkeypatch, {"failure_threshold": 2})
    probe = _StubProbe(Outcome.FAIL_503)
    runtime.register_transport("mock", "other", probe)
    pair = PairKey("m", "mock")
    _record(runtime, pair, Outcome.FAIL_503, 1000.0)
    rec = _record(runtime, pair, Outcome.FAIL_503, 1000.0)
    _assert_route(runtime, 1000.0, False, HealthState.QUARANTINED)
    assert getattr(rec, "quarantine_started_at_s", None) == 1000.0
    assert rec.quarantine_until_s == 1300.0
    rec = _record(runtime, pair, Outcome.FAIL_503, 1250.0)
    assert rec.quarantine_until_s == 1550.0
    rec = _record(runtime, pair, Outcome.FAIL_503, 1550.0, 5000.0)
    assert rec.quarantine_until_s == 1600.0
    _assert_post_ceiling(runtime, pair, probe)

def _assert_probing_release(runtime: SlidingQuarantineRuntime, pair: PairKey) -> None:
    rec = _record(runtime, pair, Outcome.FAIL_429, 1200.0)
    runtime.owner.acquire_probe(pair, 1301.0, rec.epoch, rec.recovery_generation)
    probing = _must_snapshot(runtime, pair)
    assert probing.state is HealthState.PROBING
    gen1 = probing.recovery_generation
    released = _record(runtime, pair, Outcome.SUCCESS, 1305.0)
    assert (released.state, released.recovery_generation) == (HealthState.LIVE, gen1 + 1)

def test_traffic_success_releases_quarantined_and_probing_pair(sq_isolation, sq_publish_config, monkeypatch) -> None:
    runtime, _ = _runtime(sq_isolation, sq_publish_config, monkeypatch)
    pair = PairKey("m", "mock")
    snapshot = _record(runtime, pair, Outcome.FAIL_429, 1000.0)
    gen0 = snapshot.recovery_generation
    released = _record(runtime, pair, Outcome.SUCCESS, 1100.0)
    assert (released.state, released.consecutive_failures, released.quarantine_until_s, released.samples) == (
        HealthState.LIVE, 0, 0.0, (),
    )
    assert getattr(released, "quarantine_started_at_s", None) == 0.0
    assert released.recovery_generation == gen0 + 1
    assert runtime.mirror.read_active(1100.0) == {}
    _assert_route(runtime, 1101.0, True, HealthState.LIVE)
    _assert_probing_release(runtime, pair)

def _assert_terminal_classifications(term: Outcome, pair: PairKey) -> None:
    assert _http_outcome(401) is term
    assert _http_outcome(403) is term
    refusal = RouteRefusal(401, (), b'{"error":"invalid_api_key secret_xyz"}')
    assert classify_sq_outcome(refusal, is_route_refusal=True) is term
    assert classify_sq_outcome(None, state_status_code=403) is term

    def sender(_t: Any, _p: Any, _d: Any) -> tuple[int, dict[str, str], str]:
        return 403, {}, '{"error":"eligibility check failed token_secret"}'

    target = ProbeTarget(pair, "other", True, 1, deadline_s=10.0, cleanup_s=1.0, max_tokens=16)
    result = execute_probe_request(target, 1300.0, {"model": "m"}, sender)
    assert result.outcome is term
    assert "token_secret" not in result.detail

def test_terminal_auth_and_eligibility_failures_never_extend_quarantine(
    sq_isolation, sq_publish_config, monkeypatch
) -> None:
    term = getattr(Outcome, "FAIL_TERMINAL", None)
    assert term is not None
    pair = PairKey("m", "mock")
    _assert_terminal_classifications(term, pair)
    runtime, _ = _runtime(sq_isolation, sq_publish_config, monkeypatch)
    rec0 = _record(runtime, pair, Outcome.FAIL_503, 1000.0)
    assert rec0.quarantine_until_s == 1300.0
    rec = _record(runtime, pair, term, 1200.0)
    assert rec.quarantine_until_s == 1300.0
    epoch = rec.epoch
    generation = rec.recovery_generation
    runtime.owner.acquire_probe(pair, 1301.0, epoch, generation)
    _ = _must_snapshot(runtime, pair)
    runtime.owner.apply_probe_result(ProbeResult(pair, epoch, term, 1305.0), generation)
    updated = _must_snapshot(runtime, pair)
    assert (updated.state, updated.quarantine_until_s) == (HealthState.QUARANTINED, 1300.0)

def test_single_route_limits_probes_to_one_per_interval_and_dedups_request(
    sq_isolation, sq_publish_config, monkeypatch, caplog
) -> None:
    runtime, clock = _runtime(sq_isolation, sq_publish_config, monkeypatch, {"single_route_protection_enabled": True})
    monkeypatch.setattr(sq_composition, "_runtime", runtime)
    runtime.register_transport("bridge", "other", _StubProbe(Outcome.FAIL_503))
    pair = PairKey("m", "bridge")
    _record(runtime, pair, Outcome.FAIL_503, 1000.0)
    clock.now_s = 1050.0
    route0, handler0 = _try_route("m")
    _assert_rejected(route0, handler0)
    clock.now_s = 1301.0
    with caplog.at_level(logging.INFO):
        route1, _ = _route("m")
        assert aggregate_route_allowed(route1, "m") is True
        assert selected_pair_allowed(route1) is True
    assert "m" in caplog.text
    assert "bridge" in caplog.text
    clock.now_s = 1302.0
    route2, handler2 = _try_route("m")
    _assert_rejected(route2, handler2)
    clock.now_s = 1350.0
    route2b, handler2b = _try_route("m")
    _assert_rejected(route2b, handler2b, False)
    runtime.unban(pair, 1900.0)
    _record(runtime, pair, Outcome.FAIL_503, 2000.0)
    triggered = runtime.tick(2301.0)
    _ = _must_snapshot(runtime, pair)
    assert triggered == 1
    clock.now_s = 2350.0
    route3, handler3 = _try_route("m")
    _assert_rejected(route3, handler3)

def _assert_v2_migration_and_export(env: Any) -> None:
    assert env is not None
    assert (getattr(env.records[0], "quarantine_started_at_s", None), env.records[0].quarantine_until_s) == (
        0.0, 1500.0,
    )
    export_fn = getattr(sq_checkpoint_codec, "export_checkpoint_v2", None)
    assert export_fn is not None
    exported = json.loads(export_fn(env))
    assert exported["schema_version"] == 2
    assert len(exported) == 5
    assert len(exported["records"][0]) == 10
    assert "quarantine_started_at_s" not in exported["records"][0]

def test_checkpoint_v2_migration_clamps_to_ceiling_and_exports_v2(sq_isolation) -> None:
    cfg = ConfigSnapshot(enabled=True, quarantine_ttl_s=300.0, failure_threshold=5)
    sq_isolation.checkpoint.parent.mkdir(parents=True, exist_ok=True)
    sq_isolation.checkpoint.write_text(json.dumps(_v2(1000.0)), encoding="utf-8")
    env = HealthCheckpointStore(sq_isolation.checkpoint, config=cfg).load(now_s=1200.0)
    assert env is not None
    assert env.schema_version == 3
    assert (getattr(env.records[0], "quarantine_started_at_s", None), env.records[0].quarantine_until_s) == (
        1000.0, 2500.0,
    )
    sq_isolation.checkpoint.write_text(json.dumps(_v2(0.0)), encoding="utf-8")
    env = HealthCheckpointStore(sq_isolation.checkpoint, config=cfg).load(now_s=1200.0)
    _assert_v2_migration_and_export(env)
