"""SQ route policy boundaries and expiry reconciliation."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from core.http_post_routing import PostRoute, selected_route_allowed
from core.sq_composition import SlidingQuarantineRuntime
from core.sq_route_gate import aggregate_route_allowed
from core.sq_types import Outcome, PairKey
from tests.sq_test_support import (
    sq_isolation as sq_isolation,
    sq_publish_config as sq_publish_config,
    sq_runtimes as sq_runtimes,
)
from tests.test_sq_routing import (
    MODEL,
    Handler,
    ingress,
    protection_config,
    resolved,
    runtime as runtime,
)


@pytest.mark.parametrize("transport", ["agy", "bridge"])
def test_single_route_default_still_denies(
    runtime: SlidingQuarantineRuntime, transport: str
) -> None:
    route = resolved()
    runtime.record_outcome(PairKey(MODEL, transport), Outcome.FAIL_503)
    before = runtime.owner.snapshots()
    if transport == "bridge":
        assert aggregate_route_allowed(route, MODEL) is False
    else:
        assert aggregate_route_allowed(route, MODEL) is True
    assert not selected_route_allowed(route)
    assert all(
        t[:2] == (503, "model_penalized")
        for t in cast(Handler, route.handler).terminals
    )
    assert runtime.owner.snapshots() == before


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


@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("aggregate_expired", [False, True])
def test_protection_reconciles_all_expired_pairs(
    runtime: SlidingQuarantineRuntime,
    sq_publish_config: Callable[[object], Path],
    monkeypatch: pytest.MonkeyPatch,
    protected: bool,
    aggregate_expired: bool,
) -> None:
    from core import sq_route_gate

    route = resolved()
    sq_publish_config({"sliding_quarantine": protection_config(protected)})
    now = sq_route_gate.time.time()
    aggregate, actual = PairKey(MODEL, "bridge"), PairKey(MODEL, "agy")
    runtime.record_outcome(actual, Outcome.FAIL_503, now_s=now)
    ttl = runtime.config_adapter.current().quarantine_ttl_s
    runtime.record_outcome(
        aggregate, Outcome.FAIL_503, now_s=now if aggregate_expired else now + ttl
    )
    monkeypatch.setattr(sq_route_gate.time, "time", lambda: now + ttl + 1)
    assert selected_route_allowed(route) is (protected or aggregate_expired)
    for pair in (aggregate, actual):
        record = runtime.owner.snapshot(pair)
        expected = (
            "QUARANTINED" if pair == aggregate and not aggregate_expired else "LIVE"
        )
        assert record is not None and record.state.value == expected
