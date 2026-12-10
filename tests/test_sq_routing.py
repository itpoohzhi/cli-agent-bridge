from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from core import sq_composition
from core.http_post_context import PostRequestContext
from core.http_post_routing import PostRoute, resolve_post_route, selected_route_allowed
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_route_gate import aggregate_route_allowed
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import (
    SqPaths,
    Stoppable,
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)

MODEL = "canonical-model"


class Handler:
    """The terminal rejection port records one event per refused request."""

    def __init__(self) -> None:
        self.path = "/v1/chat/completions"
        self.headers: dict[str, str] = {}
        self.terminals: list[tuple[int, str, str, str, int]] = []
        self.metadata: list[dict[str, object]] = []

    def _reject(
        self, status: int, kind: str, message: str, model: str, size: int
    ) -> None:
        self.terminals.append((status, kind, message, model, size))

    def _telemetry_meta(self, **fields: object) -> None:
        self.metadata.append(fields)


class Registry:
    def __init__(self) -> None:
        self.items = {
            key: SimpleNamespace(id=transport, owned_by="provider-owner")
            for key, transport in (("catalog-a", "agy"), ("catalog-b", "codex"))
        }

    def get(self, key: str) -> object:
        return self.items[key]


@pytest.fixture
def runtime(
    sq_isolation: SqPaths,
    sq_runtimes: list[Stoppable],
    sq_publish_config: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> SlidingQuarantineRuntime:
    sq_publish_config(
        {
            "sliding_quarantine": {
                "enabled": True,
                "failure_threshold": 1,
                "tick_interval_s": 1000.0,
            }
        }
    )
    result = SlidingQuarantineRuntime(
        SlidingQuarantineConfigAdapter(stat_ttl_s=0),
        sq_isolation.quota_cache,
        sq_isolation.checkpoint,
    )
    sq_runtimes.append(result)
    monkeypatch.setattr(sq_composition, "_runtime", result)
    return result


def ingress(
    provider: str | None = None, requested: str = "alias"
) -> PostRequestContext:
    registry, handler = Registry(), Handler()
    model = {"backend": "catalog-a", "owned_by": "provider-owner"}
    host = SimpleNamespace(
        BACKENDS=registry,
        FLEET={"models": {MODEL: model}},
        PROVIDER_SCOPES={"provider-scope": ("provider-owner",)},
        INTERNAL_MODEL_IDS=(),
        _auth_ok=lambda _h: True,
        _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _m: False),
        flag_enabled=lambda _flag: False,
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
    assert route is not None
    assert route.model_id == MODEL
    return route


def test_canonical_and_provider_ingress_share_actual_pair(
    runtime: SlidingQuarantineRuntime,
) -> None:
    """VER-009: catalog alias and provider scope lead to the same actual adapter ID."""
    runtime.record_outcome(PairKey(MODEL, "agy"), Outcome.FAIL_429)
    before = runtime.owner.snapshots()
    canonical = resolve_post_route(ingress(requested=MODEL))
    assert canonical is not None
    scoped = resolved("provider-scope")
    for route in (canonical, scoped):
        assert not selected_route_allowed(route)
        handler = cast(Handler, route.handler)
        assert len(handler.terminals) == 1
        assert handler.terminals[0][:2] == (503, "model_penalized")
        assert handler.metadata == [{"model": MODEL}]
    assert runtime.owner.snapshots() == before
    assert runtime.owner.snapshot(PairKey(MODEL, "provider-scope")) is None
    assert runtime.owner.snapshot(PairKey(MODEL, "catalog-a")) is None


def test_aggregate_compatibility_keeps_history_separate(
    runtime: SlidingQuarantineRuntime,
) -> None:
    """VER-009: bridge compatibility blocks admission without merging denominators."""
    actual, aggregate = PairKey(MODEL, "agy"), PairKey(MODEL, "bridge")
    runtime.record_outcome(actual, Outcome.SUCCESS)
    runtime.record_outcome(aggregate, Outcome.FAIL_503)
    actual_before = runtime.owner.snapshot(actual)
    aggregate_before = runtime.owner.snapshot(aggregate)
    assert actual_before is not None and len(actual_before.samples) == 1
    context = ingress()
    assert resolve_post_route(context) is None
    assert len(cast(Handler, cast(object, context.handler)).terminals) == 1
    assert runtime.owner.snapshot(actual) == actual_before
    assert runtime.owner.snapshot(aggregate) == aggregate_before
    runtime.unban(aggregate)
    route = resolved()
    assert selected_route_allowed(route)
    assert runtime.owner.snapshot(actual) == actual_before


def test_quarantined_candidate_does_not_block_healthy_alternative(
    runtime: SlidingQuarantineRuntime,
) -> None:
    """VER-009: pre-selection ignores individual candidates; selected gate is per pair."""
    runtime.record_outcome(PairKey(MODEL, "agy"), Outcome.FAIL_429)
    runtime.record_outcome(PairKey(MODEL, "codex"), Outcome.SUCCESS)
    route = resolved("provider-scope")
    route.model["routing"] = {
        "routes": [
            {"backend": "catalog-a", "weight": 1},
            {"backend": "catalog-b", "weight": 1},
        ]
    }
    before = runtime.owner.snapshots()
    assert aggregate_route_allowed(route, MODEL) is True
    assert not selected_route_allowed(route)
    route.model["backend"] = "catalog-b"
    assert selected_route_allowed(route)
    assert len(cast(Handler, route.handler).terminals) == 1
    assert runtime.owner.snapshots() == before


def test_repeated_denied_admissions_create_no_failure_samples(
    runtime: SlidingQuarantineRuntime,
) -> None:
    """VER-009: rejected admission emits terminals but never extends TTL or history."""
    pair = PairKey(MODEL, "agy")
    runtime.record_outcome(pair, Outcome.FAIL_429)
    before = runtime.owner.snapshot(pair)
    for _ in range(4):
        route = resolved()
        assert not selected_route_allowed(route)
        assert len(cast(Handler, route.handler).terminals) == 1
    assert runtime.owner.snapshot(pair) == before
