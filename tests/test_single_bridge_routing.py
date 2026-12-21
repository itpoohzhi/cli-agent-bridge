"""Роутинг-контракты single-bridge реформы: eligible прямые транспорты (W1-3, AD-006)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from core.provider_manifest import TransportDirect
from tests.test_transport_routing import ROOT, feature_api, provider
from tests.transport_test_support import semantic_equal


@pytest.mark.semantic_red("pure_compile_owner")
def test_direct_transport_routes_eligible() -> None:
    """Direct-транспорт (kind: agy без bridge) компилируется в маршруты хаба."""
    api = feature_api("core.catalog_routes", "pure_compile_owner")
    live = (provider("alpha", 5, 20), provider("beta", 5, 10), provider("gamma", 5, 10))
    disabled = replace(provider("disabled", 10000, 0), enabled=False)
    direct = replace(
        provider("direct", 5, 10000),
        transport=replace(live[0].transport, bridge=None, direct=TransportDirect()),
    )
    routing = api.compile_model_routing((*live, disabled, direct), "alpha")
    semantic_equal(routing["legacy_backend"], "beta", "pure_compile_owner")
    assert [r["backend"] for r in routing["routes"]] == ["alpha", "beta", "direct", "gamma"]


@pytest.mark.semantic_red("pure_compile_owner")
def test_transportless_provider_still_excluded() -> None:
    """Провайдер без какого-либо транспорта остаётся исключённым (fail-closed)."""
    api = feature_api("core.catalog_routes", "pure_compile_owner")
    live = (provider("alpha", 5, 20), provider("beta", 5, 10))
    none_transport = replace(
        provider("ghost", 5, 10000), transport=replace(live[0].transport, bridge=None)
    )
    routing = api.compile_model_routing((*live, none_transport), "alpha")
    assert [r["backend"] for r in routing["routes"]] == ["alpha", "beta"]


def test_compile_pipeline_includes_direct_provider() -> None:
    """Direct-only провайдер (kind: agy, без bridge) компилируется как владелец моделей."""
    import json

    from adapters import ADAPTER_KINDS
    from core.fleet_compiler import compile_catalog
    from tests.test_transport_routing import MODEL, provider

    current = json.loads((ROOT / "fleet.json").read_bytes())
    header = {key: current[key] for key in ("schema_version", "image_limits", "admission")}
    header.update(default_model=MODEL, aliases={})
    direct = replace(
        provider("agydirect", 5, 10),
        kind="agy",
        transport=replace(provider("x").transport, bridge=None, direct=TransportDirect()),
    )
    result = compile_catalog(
        header, (provider("alpha", 5, 20), direct),
        kinds=ADAPTER_KINDS, now="2026-11-14T00:00:00Z",
    )
    fleet = result.fleet
    ids = [m["id"] for m in fleet["models"]]
    assert MODEL in ids
    owner = next(m for m in fleet["models"] if m["id"] == MODEL)
    assert owner["backend"] == "agydirect"
    assert "agydirect" in fleet["backends"]
