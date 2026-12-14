from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, cast

import pytest

from core import runtime_env, sq_composition
from core.http_post_context import PostRequestContext
from core.http_post_routing import PostRoute, resolve_post_route, selected_route_allowed
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_route_gate import aggregate_route_allowed
from core.sq_transition import PairHealthRecord
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import (
    SqPaths,
    Stoppable,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

MODEL = "canonical-model"
PROTECTION_KEY = "single_route_protection_enabled"
LONG_PROTECTION = "BRIDGE_SLIDING_QUARANTINE_SINGLE_ROUTE_PROTECTION_ENABLED"
SHORT_PROTECTION = "BRIDGE_SQ_SINGLE_ROUTE_PROTECTION_ENABLED"
_CLOCK_SEEDS = itertools.count(1_800_000_000, 10_000)

class FakeClock:
    def __init__(self) -> None:
        self.now = float(next(_CLOCK_SEEDS))

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now

class SqEnv(NamedTuple):
    runtime: SlidingQuarantineRuntime
    publish: Callable[[object], Path]
    clock: FakeClock
    monkeypatch: pytest.MonkeyPatch

class Handler:
    def __init__(self) -> None:
        self.path = "/v1/chat/completions"
        self.headers: dict[str, str] = {}
        self.terminals: list[tuple[int, str, str, str, int]] = []
        self.terminal_headers: list[dict[str, str] | None] = []
        self.metadata: list[dict[str, object]] = []

    def _reject(
        self,
        status: int,
        kind: str,
        *rest: object,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        msg = str(rest[0]) if rest else ""
        model = str(rest[1]) if len(rest) > 1 else ""
        size = cast(int, rest[2]) if len(rest) > 2 else 0
        self.terminals.append((status, kind, msg, model, size))
        self.terminal_headers.append(extra_headers)

    def _telemetry_meta(self, **fields: object) -> None:
        self.metadata.append(fields)

def sq_config(protection: bool | None = None) -> dict[str, object]:
    cfg: dict[str, object] = {"enabled": True, "failure_threshold": 1, "tick_interval_s": 1000.0}
    if protection is not None:
        cfg[PROTECTION_KEY] = protection
    return cfg

@pytest.fixture
def sq_env(
    sq_isolation: SqPaths,
    sq_runtimes: list[Stoppable],
    sq_publish_config: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> SqEnv:
    clock = FakeClock()
    monkeypatch.setattr("time.time", clock)
    sq_publish_config({"sliding_quarantine": sq_config()})
    rt = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    sq_runtimes.append(rt)
    monkeypatch.setattr(sq_composition, "_runtime", rt)
    return SqEnv(rt, sq_publish_config, clock, monkeypatch)

def ingress(provider: str | None = None, requested: str = "alias") -> PostRequestContext:
    items = {
        k: SimpleNamespace(id=t, owned_by="provider-owner")
        for k, t in (("catalog-a", "agy"), ("catalog-b", "codex"))
    }
    registry = SimpleNamespace(items=items, get=items.__getitem__)
    handler, model = Handler(), {"backend": "catalog-a", "owned_by": "provider-owner"}
    host = SimpleNamespace(
        BACKENDS=registry,
        FLEET={"models": {MODEL: model}},
        PROVIDER_SCOPES={"provider-scope": ("provider-owner",)},
        INTERNAL_MODEL_IDS=(),
        _auth_ok=lambda _h: True,
        flag_enabled=lambda _flag: False,
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _m: False),
        _resolve_model_alias=lambda _m, _models: (MODEL, None),
        _get_published_models=lambda: {MODEL: (registry.get("catalog-a"), model)},
        _quarantine_denial=lambda *_args: None,
    )
    context = PostRequestContext(cast(Any, handler), cast(Any, host))
    context.provider_id = provider
    context.prepare_route(b"{}", {"model": requested})
    return context

def resolved(provider: str | None = None) -> PostRoute:
    route = resolve_post_route(ingress(provider))
    assert route is not None and route.model_id == MODEL
    return route

def make_routes(
    count: int, backends: list[str] | None = None, provider: str | None = None
) -> list[PostRoute]:
    routes = [resolved(provider) for _ in range(count)]
    if backends is not None:
        for route in routes:
            route.model["routing"] = {"routes": [{"backend": b} for b in backends]}
    return routes

def assert_rejected_503(route: PostRoute) -> None:
    handler = cast(Handler, route.handler)
    assert len(handler.terminals) == 1
    assert handler.terminals[0][:2] == (503, "model_penalized")
    headers = handler.terminal_headers[0]
    assert headers is not None and int(headers["Retry-After"]) >= 1

def assert_probe_allowed(route: PostRoute) -> None:
    assert aggregate_route_allowed(route, MODEL) is True
    assert selected_route_allowed(route) is True
    assert cast(Handler, route.handler).terminals == []

def assert_route_denied(route: PostRoute, transport: str) -> None:
    agg = aggregate_route_allowed(route, MODEL)
    if transport == "bridge":
        assert agg is False
    else:
        assert agg is True and not selected_route_allowed(route)
    assert_rejected_503(route)

def publish_protection_source(sq_env: SqEnv, source: str) -> None:
    payload: dict[str, object] = {
        "sliding_quarantine": sq_config(True if source == "nested" else None)
    }
    if source in ("long", "short"):
        key = LONG_PROTECTION if source == "long" else SHORT_PROTECTION
        payload[key] = True
    elif source.startswith("env-"):
        sq_env.monkeypatch.setenv(LONG_PROTECTION, source.removeprefix("env-"))
    sq_env.publish(payload)

def quarantine(sq_env: SqEnv, transport: str, outcome: Outcome) -> tuple[PairHealthRecord, ...]:
    sq_env.clock.advance(1.0)
    sq_env.runtime.record_outcome(PairKey(MODEL, transport), outcome, now_s=sq_env.clock())
    return sq_env.runtime.owner.snapshots()

def history_key(snaps: tuple[PairHealthRecord, ...]) -> list[tuple[object, ...]]:
    return [
        (
            r.pair,
            r.state,
            r.consecutive_failures,
            r.quarantine_started_at_s,
            r.quarantine_until_s,
        )
        for r in snaps
    ]

def test_canonical_and_provider_ingress_share_actual_pair(sq_env: SqEnv) -> None:
    """VER-009: catalog alias and provider scope lead to the same actual adapter ID."""
    rt = sq_env.runtime
    rt.record_outcome(PairKey(MODEL, "agy"), Outcome.FAIL_429)
    before = rt.owner.snapshots()
    canonical = resolve_post_route(ingress(requested=MODEL))
    assert canonical is not None
    for route in (canonical, resolved("provider-scope")):
        assert not selected_route_allowed(route)
        assert_rejected_503(route)
        assert cast(Handler, route.handler).metadata == [{"model": MODEL}]
    assert rt.owner.snapshots() == before
    assert rt.owner.snapshot(PairKey(MODEL, "provider-scope")) is None
    assert rt.owner.snapshot(PairKey(MODEL, "catalog-a")) is None

def test_aggregate_compatibility_keeps_history_separate(sq_env: SqEnv) -> None:
    """VER-009: bridge compatibility blocks admission without merging denominators."""
    rt = sq_env.runtime
    actual, aggregate = PairKey(MODEL, "agy"), PairKey(MODEL, "bridge")
    rt.record_outcome(actual, Outcome.SUCCESS)
    rt.record_outcome(aggregate, Outcome.FAIL_503)
    actual_before, agg_before = rt.owner.snapshot(actual), rt.owner.snapshot(aggregate)
    assert actual_before is not None and len(actual_before.samples) == 1
    context = ingress()
    assert resolve_post_route(context) is None
    assert len(cast(Handler, cast(object, context.handler)).terminals) == 1
    assert rt.owner.snapshot(actual) == actual_before
    assert rt.owner.snapshot(aggregate) == agg_before
    rt.unban(aggregate)
    assert selected_route_allowed(resolved())
    assert rt.owner.snapshot(actual) == actual_before

def test_quarantined_candidate_does_not_block_healthy_alternative(sq_env: SqEnv) -> None:
    """VER-009: pre-selection ignores individual candidates; selected gate is per pair."""
    rt = sq_env.runtime
    rt.record_outcome(PairKey(MODEL, "agy"), Outcome.FAIL_429)
    rt.record_outcome(PairKey(MODEL, "codex"), Outcome.SUCCESS)
    route = resolved("provider-scope")
    route.model["routing"] = {
        "routes": [{"backend": b, "weight": 1} for b in ("catalog-a", "catalog-b")]
    }
    before = rt.owner.snapshots()
    assert aggregate_route_allowed(route, MODEL) is True
    assert not selected_route_allowed(route)
    route.model["backend"] = "catalog-b"
    assert selected_route_allowed(route)
    assert len(cast(Handler, route.handler).terminals) == 1
    assert rt.owner.snapshots() == before

def test_repeated_denied_admissions_create_no_failure_samples(sq_env: SqEnv) -> None:
    """VER-009: rejected admission emits terminals but never extends TTL or history."""
    rt, pair = sq_env.runtime, PairKey(MODEL, "agy")
    rt.record_outcome(pair, Outcome.FAIL_429)
    before = rt.owner.snapshot(pair)
    for _ in range(4):
        route = resolved()
        assert not selected_route_allowed(route)
        assert len(cast(Handler, route.handler).terminals) == 1
    assert rt.owner.snapshot(pair) == before

@pytest.mark.parametrize("source", ["nested", "long", "short", "env-true", "env-1"])
@pytest.mark.parametrize("backends", [None, ["catalog-a"], ["catalog-a", "catalog-a"]])
@pytest.mark.parametrize("transport", ["agy", "bridge"])
def test_single_route_protection_preserves_quarantine_history(
    sq_env: SqEnv, source: str, backends: list[str] | None, transport: str
) -> None:
    first, probe, second = make_routes(3, backends)
    publish_protection_source(sq_env, source)
    before = quarantine(sq_env, transport, Outcome.FAIL_503)
    snaps = sq_env.runtime.owner.snapshots()
    assert snaps and snaps[0].state.value == "QUARANTINED"
    assert_route_denied(first, transport)
    assert sq_env.runtime.owner.snapshots() == before
    sq_env.clock.advance(301.0)
    assert_probe_allowed(probe)
    assert_route_denied(second, transport)
    assert history_key(sq_env.runtime.owner.snapshots()) == history_key(before)
    assert sq_env.runtime.owner.snapshots()[0].last_probe_at_s > 0.0

@pytest.mark.parametrize("scoped", [False, True])
def test_protection_counts_provider_eligible_routes(sq_env: SqEnv, scoped: bool) -> None:
    provider = "provider-scope" if scoped else None
    first, probe = make_routes(2, ["catalog-a", "catalog-b"], provider)
    for route in (first, probe):
        route.host.PROVIDER_SCOPES = {"provider-scope": ("catalog-a",)}
    sq_env.publish({"sliding_quarantine": sq_config(True)})
    before = quarantine(sq_env, "agy", Outcome.FAIL_429)
    assert_route_denied(first, "agy")
    if not scoped:
        first.model["backend"] = "catalog-b"
        assert selected_route_allowed(first) is True
    sq_env.clock.advance(301.0)
    if scoped:
        assert_probe_allowed(probe)
    else:
        assert_route_denied(probe, "agy")
    assert history_key(sq_env.runtime.owner.snapshots()) == history_key(before)

@pytest.mark.parametrize("transport", ["agy", "bridge"])
def test_protection_restartless_kill_switch(sq_env: SqEnv, transport: str) -> None:
    probe, blocked = make_routes(2)
    path = sq_env.publish({"sliding_quarantine": sq_config(True)})
    before = quarantine(sq_env, transport, Outcome.FAIL_503)
    sq_env.clock.advance(301.0)
    assert_probe_allowed(probe)
    checked_at = runtime_env.time.monotonic()
    path.write_text(json.dumps({"sliding_quarantine": sq_config(False)}), encoding="utf-8")
    sq_env.monkeypatch.setattr(runtime_env.time, "monotonic", lambda: checked_at + 1.0)
    sq_env.clock.advance(301.0)
    assert_route_denied(blocked, transport)
    assert history_key(sq_env.runtime.owner.snapshots()) == history_key(before)
