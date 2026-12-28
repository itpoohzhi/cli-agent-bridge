"""Бюджет по скомпилированному каталогу (openkodo primary) и quota_pair_key в admission."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from core.fallback_admission import evaluate_route_budget_and_modality
from tests import flash_incident_fixtures as fx
from tests.test_quota_fallback_dispatch import _response, _scoped, _setup

FLEET = Path(__file__).resolve().parents[1] / "fleet.json"


@pytest.fixture(autouse=True)
def _default_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("BRIDGE_DEFAULT_SAFETY_MARGIN", "BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", "BRIDGE_DEFAULT_OUTPUT_CAP"):
        monkeypatch.delenv(key, raising=False)


def _flash_routes() -> list[tuple[str, float, dict[str, Any]]]:
    """(backend, weight, entry) в порядке weight desc, priority asc — как отбор маршрутов."""
    models = cast(list[dict[str, Any]], json.loads(FLEET.read_text(encoding="utf-8"))["models"])
    model = next(m for m in models if m["id"] == fx.DEEPSEEK_FLASH_MODEL)
    routes = cast(list[dict[str, Any]], model["routing"]["routes"])
    ordered = sorted(routes, key=lambda r: (-r["weight"], r["priority"]))
    merged = (
        {
            **model,
            "backend": r["backend"],
            "max_tokens": r["max_tokens"],
            "output_budget_injection": r.get(
                "output_budget_injection",
                model.get("output_budget_injection", True),
            ),
        }
        for r in ordered
    )
    return [(r["backend"], r["weight"], entry) for r, entry in zip(ordered, merged, strict=True)]


def _limit(payload: Mapping[str, object], entry: Mapping[str, object]) -> object:
    prepared, error, _ = evaluate_route_budget_and_modality(payload, entry, model_id=fx.DEEPSEEK_FLASH_MODEL)
    assert error is None
    return prepared["max_tokens"]


def test_catalog_keeps_openkodo_primary_and_each_route_owns_its_cap() -> None:
    routes = _flash_routes()
    assert [(backend, weight) for backend, weight, _ in routes] == [
        ("openkodo", 100), ("opencode-go", 0),
    ]
    primary, reserve = routes[0][2], routes[1][2]
    omitted = fx.make_budget_incident_payload()
    assert _limit(omitted, primary) == fx.OPENKODO_PRIMARY_OUTPUT_CAP
    # AD-001/F-007: без явного лимита при недоверенной оценке входа reserve не получает свой cap вслепую.
    assert _limit(omitted, reserve) == fx.COMPACTION_OUTPUT_DEFAULT
    explicit = fx.make_budget_incident_payload(max_tokens=500_000)
    assert _limit(explicit, primary) == fx.OPENKODO_PRIMARY_OUTPUT_CAP
    assert _limit(explicit, reserve) == fx.DEEPSEEK_OUTPUT_CAP  # reserve не наследует clamp primary
    assert explicit["max_tokens"] == 500_000 and "max_tokens" not in omitted


@pytest.mark.asyncio
async def test_quota_pair_blocks_reach_admission_report_without_network() -> None:
    harness = _setup()
    _scoped(harness, ("acct", "other"))
    harness.breaker.blocked.update(("model-a@acct", "model-b@other"))
    response = await harness.dispatcher.dispatch(harness.request)
    assert response.status_code == 429 and not harness.transport.calls
    assert response.headers["x-bridge-fallback-attempts"] == "0"
    rejections = response.payload["error"]["candidate_rejections"]
    assert [(r["candidate"], r["reason"]) for r in rejections] == [
        ("model-a", "quota_quarantined"), ("model-b", "quota_quarantined"),
    ]


@pytest.mark.asyncio
async def test_quota_pair_of_foreign_scope_does_not_exclude_candidate() -> None:
    harness = _setup()
    _scoped(harness, ("acct", "other"))
    harness.breaker.blocked.add("model-a@other")
    harness.transport.outcomes = [_response(payload={"choices": []})]
    response = await harness.dispatcher.dispatch(harness.request)
    assert response.status_code == 200
    assert [call[0]["model"] for call in harness.transport.calls] == ["model-a"]
