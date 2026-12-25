"""Targeted tests for neuralwatt (Standard non-flex) provider manifest and 100% routing priority."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from adapters import ADAPTER_KINDS
from core.backend_adapter import AdapterRegistry, build_catalog
from core.fleet_compiler import compile_from_disk
from core.http_post_context import PostRequestContext
from core.http_post_routing import resolve_post_route
from core.routing_weights_domain import WeightsOverrideDoc, apply_weight_overrides, build_catalog_routing_view
from core.provider_manifest import load_manifests, providers_dir
from core.transport_routing import route_order

ROOT = Path(__file__).resolve().parents[1]


def test_neuralwatt_standard_manifest_loaded_and_valid() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    by_id = {m.provider_id: m for m in loaded.manifests}
    assert "neuralwatt" in by_id
    assert "neuralwatt-flex" in by_id
    m = by_id["neuralwatt"]
    assert m.kind == "passthrough"
    assert m.enabled is False
    assert m.priority == 5
    assert m.routing.weight == 0
    assert m.owned_by == "neuralwatt"
    assert m.limits.max_concurrent == 20
    assert m.limits.quota_group == "neuralwatt"
    assert m.limits.timeout_s == 900
    # Единый активный OpenCode Go остаётся включённым failover-резервом (weight 0)
    assert by_id["opencode-go"].enabled is True
    assert by_id["opencode-go"].routing.weight == 0
    assert by_id["opencode-go-sub1"].enabled is False
    assert by_id["opencode-go-sub1"].routing.weight == 0
    assert by_id["opencode-go-sub2"].enabled is False
    assert by_id["opencode-go-sub2"].routing.weight == 0


def test_openkodo_primary_and_opencode_go_neuralwatt_reserve_order() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert "neuralwatt" in fleet["backends"]
    assert "neuralwatt-flex" in fleet["backends"]
    backend = fleet["backends"]["neuralwatt"]
    assert backend["base_url"] == "http://127.0.0.1:10830/neuralwatt/v1"
    assert backend["api_key_env"] == "NEURALWATT_API_KEY"
    assert backend["max_concurrent"] == 20

    models_by_id = {m["id"]: m for m in fleet["models"]}
    ds = models_by_id["deepseek-v4.1-flash"]
    assert ds["backend"] == "openkodo"
    assert ds["upstream_model"] == "deepseek-v4.1-flash-1214"
    assert ds["name"] == "DeepSeek V4.1 Flash (OpenKodo upstream 1214)"
    assert ds["efforts"] == ["off", "low", "high", "max"]
    assert ds["default_effort"] == "high"
    assert ds["context_window"] == 1000000
    assert ds["max_tokens"] == 65536

    # Директива владельца 26.12.2026: neuralwatt/flex/speed отключены (enabled: false, weight: 0).
    assert backend["enabled"] is False
    assert fleet["backends"]["neuralwatt-flex"]["enabled"] is False
    assert fleet["backends"]["neuralwatt-speed"]["enabled"] is False
    routes = {r["backend"]: (r["weight"], r["priority"]) for r in ds["routing"]["routes"]}
    assert routes == {
        "openkodo": (100, 3),
        "opencode-go": (0, 4),
    }
    for i in range(100):
        order = list(route_order("deepseek-v4.1-flash", ds, f"seed-{i}"))
        assert order == ["openkodo", "opencode-go"]

    # Модели только на NeuralWatt Standard/Flex остаются в raw fleet.json с отключённым backend.
    for mid in ("glm-5.3", "glm-5.3-flash"):
        assert models_by_id[mid]["backend"] == "neuralwatt"
        assert fleet["backends"][models_by_id[mid]["backend"]]["enabled"] is False
    assert models_by_id["glm-5.3"]["efforts"] == ["low", "high", "max"]
    assert models_by_id["glm-5.3"]["default_effort"] == "max"
    assert models_by_id["glm-5.3"].get("input", ["text"]) == ["text"]
    assert fleet["aliases"]["glm-5.3-max"] == {"backend_id": "glm-5.3", "backend": "neuralwatt", "effort": "max"}
    for mid in ("kimi-k3.1-pro-flex", "deepseek-v4.1-flash-flex", "glm-5.3-flex", "mimo-v2.6-pro-flex"):
        assert models_by_id[mid]["backend"] == "neuralwatt-flex"
        assert fleet["backends"][models_by_id[mid]["backend"]]["enabled"] is False


def test_compile_from_disk_accepts_neuralwatt_and_flex_together() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    assert "neuralwatt" not in res.rejected_providers
    assert "neuralwatt-flex" not in res.rejected_providers
    assert "neuralwatt" in res.fleet["backends"]
    assert "neuralwatt-flex" in res.fleet["backends"]
    ds_entry = next(m for m in res.fleet["models"] if m["id"] == "deepseek-v4.1-flash")
    assert ds_entry["backend"] == "openkodo"


def test_deepseek_public_card_advertises_openkodo_caps_and_max_without_internal_gate() -> None:
    import server

    assert "deepseek-v4.1-flash" not in server.INTERNAL_MODEL_IDS
    assert "deepseek-v4.1-flash-free" in server.INTERNAL_MODEL_IDS
    card = next(c for c in server._build_models_list() if c["id"] == "deepseek-v4.1-flash")
    assert card["owned_by"] == "openkodo"
    assert card["max_output_tokens"] == 65536
    fields = server.resolve_model_effort_fields("deepseek-v4.1-flash", server._effort_specs())
    assert fields is not None
    assert tuple(fields.supported_efforts) == ("off", "low", "high", "max")
    assert server._resolve_model_alias("deepseek-v4.1-flash-max", server.FLEET["models"]) == (
        "deepseek-v4.1-flash",
        "max",
    )


def test_strip_zero_temperature_for_deepseek_reasoning_only() -> None:
    from core.param_adapter import strip_zero_temperature_for_reasoning

    # Active reasoning (explicit high/xhigh/max or default) strips temperature <= 0.0
    for effort in ("low", "high", "xhigh", "max", None):
        body = {"model": "deepseek-v4.1-flash", "temperature": 0.0}
        if effort is not None:
            body["reasoning_effort"] = effort
        out = strip_zero_temperature_for_reasoning(body, "deepseek-v4.1-flash", logical_effort=effort)
        assert "temperature" not in out
        assert body["temperature"] == 0.0  # input not mutated

    # Positive temperature preserved
    kept_pos = strip_zero_temperature_for_reasoning(
        {"model": "deepseek-v4.1-flash", "reasoning_effort": "high", "temperature": 0.6},
        "deepseek-v4.1-flash",
        logical_effort="high",
    )
    assert kept_pos["temperature"] == 0.6

    # Reasoning off preserves temperature=0.0 (each marker tested independently)
    for body, logical in (
        ({"model": "deepseek-v4.1-flash", "reasoning_effort": "none", "temperature": 0.0}, None),
        ({"model": "deepseek-v4.1-flash", "reasoning_effort": "off", "temperature": 0.0}, None),
        ({"model": "deepseek-v4.1-flash", "thinking": {"type": "disabled"}, "temperature": 0.0}, None),
        ({"model": "deepseek-v4.1-flash", "thinking": {"enabled": False}, "temperature": 0.0}, None),
        ({"model": "deepseek-v4.1-flash", "chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.0}, None),
        ({"model": "deepseek-v4.1-flash", "temperature": 0.0}, "off"),
    ):
        kept = strip_zero_temperature_for_reasoning(body, "deepseek-v4.1-flash", logical_effort=logical)
        assert kept["temperature"] == 0.0, (body, logical)

    # Non-NeuralWatt failover (opencode-go) preserves temperature=0.0
    kept_go = strip_zero_temperature_for_reasoning(
        {"model": "deepseek-v4.1-flash", "reasoning_effort": "high", "temperature": 0.0},
        "deepseek-v4.1-flash",
        logical_effort="high",
        backend_id="opencode-go",
    )
    assert kept_go["temperature"] == 0.0

    # Other models untouched
    kept_other = strip_zero_temperature_for_reasoning(
        {"model": "gpt-6.1-sol", "reasoning_effort": "high", "temperature": 0.0},
        "gpt-6.1-sol",
        logical_effort="high",
    )
    assert kept_other["temperature"] == 0.0


def test_manifest_and_legacy_dispatch_strip_zero_temp_symmetrically() -> None:
    from types import SimpleNamespace

    from core import manifest_dialect_dispatch as mdd

    nw_params = {
        "effort_field": "reasoning_effort",
        "effort_map": {"off": {"reasoning_effort": "none"}},
        "adaptive_whitelist": ["reasoning_effort", "temperature", "top_p"],
        "strip_always": ["thinking"],
    }
    adapter = SimpleNamespace(adapter_id="neuralwatt", config={"params": nw_params})
    handler = SimpleNamespace(headers={})

    for fn in (
        lambda prep, req: mdd._apply_manifest_dialect(
            prep,
            SimpleNamespace(model={"backend": "neuralwatt"}, model_id="deepseek-v4.1-flash", request=req, alias_effort=None, handler=handler),
            SimpleNamespace(request=req),
            adapter,
            nw_params,
        ),
        lambda prep, req: mdd._apply_legacy_passthrough_transforms(
            prep,
            SimpleNamespace(model={"backend": "neuralwatt"}, model_id="deepseek-v4.1-flash", request=req, alias_effort=None, handler=handler),
            SimpleNamespace(request=req),
            adapter,
        ),
    ):
        req_high = {"model": "deepseek-v4.1-flash", "reasoning_effort": "xhigh", "temperature": 0.0}
        out_high = fn(dict(req_high), req_high)
        assert "temperature" not in out_high

        req_off = {"model": "deepseek-v4.1-flash", "thinking": {"type": "disabled"}, "temperature": 0.0}
        out_off = fn(dict(req_off), req_off)
        assert out_off["temperature"] == 0.0


def test_neuralwatt_concurrency_quota_invariants() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    by_id = {m.provider_id: m for m in loaded.manifests}
    nw = by_id["neuralwatt"].limits.max_concurrent
    nw_speed = by_id["neuralwatt-speed"].limits.max_concurrent
    nw_flex = by_id["neuralwatt-flex"].limits.max_concurrent
    # Приказ владельца 2026-12-05: max_concurrent=20 у каждой группы. Сумма 60 осознанно
    # больше floor(15)/burst_ceiling(20) аккаунта: при пике upstream отдаёт 429 -> retry/failover.
    burst_ceiling = 20
    assert (nw, nw_speed, nw_flex) == (20, 20, 20)
    assert max(nw, nw_speed, nw_flex) <= burst_ceiling


def test_fleet_max_tokens_cache_does_not_poison_on_parse_error(tmp_path: Path, monkeypatch) -> None:
    import server

    bad = tmp_path / "fleet.json"
    bad.write_text("{broken-json", encoding="utf-8")
    monkeypatch.setattr(server, "FLEET_PATH", bad)
    monkeypatch.setattr(server, "_FLEET_MAX_TOKENS_CACHE", (None, {}))
    assert server._fleet_max_tokens_map() == {}
    assert server._FLEET_MAX_TOKENS_CACHE == (None, {})
    assert server._model_max_output_tokens({}, "deepseek-v4.1-flash") == server.MAX_OUTPUT_TOKENS


@pytest.fixture
def runtime_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import server
    monkeypatch.setattr(server, "EFFORT_ALIAS_ENABLED", True)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_ROUTING_ZERO_WEIGHT_OVERRIDE_EXCLUDE", "true")
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    disabled = {"neuralwatt", "neuralwatt-flex", "neuralwatt-speed"}
    doc = WeightsOverrideDoc(providers={p: 0 for p in fleet["backends"] if p in disabled or p.startswith("dashscope-intl")})
    lock = json.loads((ROOT / "catalog.lock.json").read_text(encoding="utf-8"))
    view = build_catalog_routing_view(fleet, doc, lock)
    for bid, cfg in fleet["backends"].items():
        if cfg.get("enabled", True):
            assert bid not in disabled and "/neuralwatt" not in str(cfg.get("base_url", ""))
            assert "api.neuralwatt.com" not in str(cfg.get("base_url", ""))
    assert all(view["providers"][bid]["enabled"] is False for bid in disabled)
    assert "kimi-k3.1-pro-max" not in fleet["aliases"]
    catalog = build_catalog(fleet, ADAPTER_KINDS)
    for mid, model in catalog["models"].items():
        if "routing" in model:
            model["routing"] = apply_weight_overrides(mid, model["routing"], doc)
    registry = AdapterRegistry.from_fleet(catalog, ADAPTER_KINDS, lambda: catalog)
    host = SimpleNamespace(FLEET=catalog, BACKENDS=registry, PROVIDER_SCOPES={}, INTERNAL_MODEL_IDS=set(),
        _auth_ok=lambda _h: True, _MODEL_NOTES_FILTER=SimpleNamespace(is_blocked=lambda _m: False),
        _PENALTY_TRACKER=SimpleNamespace(get_model_status=lambda _m: {"is_penalized": False}),
        flag_enabled=lambda name: name == "BRIDGE_TRANSPORT_ROUTING_ENABLED",
        _resolve_model_alias=server._resolve_model_alias, clamp_effort_downward=server.clamp_effort_downward,
        describe_clamp=server.describe_clamp, _LOG_EFFORT_MAX=server._LOG_EFFORT_MAX, _log=Mock())
    try:
        assert {a.id for a in registry.adapters()}.isdisjoint(disabled)
        yield host, view
    finally:
        registry.shutdown()


@pytest.mark.parametrize("model_id,suffix,expected", [
    ("glm-5.3", None, None), ("glm-5.3", "max", None),
    ("glm-5.3-flash", None, None), ("glm-5.3-flash", "high", None),
    ("deepseek-v4.1-flash-flex", None, None), ("deepseek-v4.1-flash-flex", "high", None),
    ("glm-5.3-flex", None, None), ("glm-5.3-flex", "high", None),
    ("kimi-k3.1-pro-flex", None, None), ("kimi-k3.1-pro-flex", "high", None),
    ("mimo-v2.6-pro-flex", None, None), ("mimo-v2.6-pro-flex", "high", None),
    ("deepseek-v4.1-flash", None, ["openkodo", "opencode-go"]), ("deepseek-v4.1-flash", "max", ["openkodo", "opencode-go"]),
    ("deepseek-v4.1-flash-speed", None, ["opencode-go"]), ("deepseek-v4.1-flash-speed", "high", ["opencode-go"]),
    ("kimi-k3.1-pro", None, []), ("kimi-k3.1-pro", "high", []), ("kimi-k3.1-pro", "max", []),
])
def test_runtime_neuralwatt_alias_routes(runtime_catalog, model_id: str, suffix: str | None, expected) -> None:
    host, view = runtime_catalog
    requested = f"{model_id}-{suffix}" if suffix else model_id
    handler = SimpleNamespace(path="/v1/chat/completions", headers={}, _reject=Mock(), _send=Mock(), _telemetry_meta=Mock())
    context = PostRequestContext(cast(Any, handler), cast(Any, host))
    context.prepare_route(b"{}", {"model": requested})
    route = resolve_post_route(context)
    if expected is None:
        assert route is None, requested
        handler._reject.assert_called_once()
        assert handler._reject.call_args.args[:2] == (404, "model_not_found")
        assert view["models"][model_id]["category"] == "disabled_only"
        assert host.BACKENDS.adapter_for_model(model_id) is None
        return
    assert route is not None and route.model_id == model_id
    assert route.alias_effort == suffix
    assert not route.model["backend"].startswith("neuralwatt")
    assert host.BACKENDS.adapter_for_model(model_id).id == route.model["backend"]
    if model_id == "kimi-k3.1-pro" and suffix == "max":
        assert route.model["backend"] == "dashscope-intl"
        assert host.clamp_effort_downward(
            suffix, route.model["efforts"], route.model.get("default_effort", "medium")
        ) == ("xhigh", True)
    for seed in range(10):
        assert list(route_order(route.model_id, route.model, f"seed-{seed}")) == expected
    handler._reject.assert_not_called()
    handler._send.assert_not_called()
