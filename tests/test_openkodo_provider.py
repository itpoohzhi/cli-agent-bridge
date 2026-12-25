"""Контракты провайдера openkodo (OpenKodo, api.openkodo.ai) без сети и чтения ключей."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "openkodo"
OK_URL = "http://127.0.0.1:10830/openkodo/v1"


def _manifest() -> dict[str, Any]:
    doc = yaml.safe_load((ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _fleet() -> dict[str, Any]:
    doc = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def test_manifest_shape_is_loopback_passthrough() -> None:
    doc = _manifest()
    assert doc["manifest_version"] == 1
    assert doc["provider_id"] == PROVIDER
    assert doc["kind"] == "passthrough"
    assert doc["enabled"] is True
    assert doc["transport"]["bridge"]["base_url"] == OK_URL
    assert doc["allow_base_url"] == [
        {"scheme": "http", "host": "127.0.0.1", "port": 10830, "path_prefix": "/openkodo"}
    ]


def test_manifest_points_key_at_file_not_literal() -> None:
    http = _manifest()["transport"]["direct"]["http"]
    ref = http["api_key_ref"]
    assert ref == {"fallback_file": "~/.config/opencode/openkodo.key"}
    assert "api_key" not in http


def test_provider_weight_zero_with_model_route_weight() -> None:
    doc = _manifest()
    assert doc["routing"]["weight"] == 0


def test_new_1214_model_is_primary_with_supported_efforts() -> None:
    model = _manifest()["models_overrides"]["deepseek-v4.1-flash-1214"]
    assert model["route_weight"] == 100
    assert model["efforts"] == ["off", "low", "high", "max"]
    assert "medium" not in model["efforts"]
    assert model["default_effort"] == "high"
    assert model["context_window"] == 1000000
    assert model["max_tokens"] == 65536


def test_1214_model_confirms_vision_passthrough() -> None:
    """Vision подтверждён живой пробой через :10830/openkodo/v1 (PNG 32x32, HTTP 200, image_tokens=184)."""
    model = _manifest()["models_overrides"]["deepseek-v4.1-flash-1214"]
    assert model["input"] == ["text", "image"]
    assert model["images"]["status"] == "confirmed"
    assert model["images"]["method"] == "passthrough-image-url"
    assert model["images"]["proof"]["formats"] == ["image/png"]
    assert model["images"]["proof"]["verified_at"] == "2026-12-21"

    fleet_model = _model(_fleet(), "deepseek-v4.1-flash-1214")
    assert fleet_model["input"] == ["text", "image"]
    assert fleet_model["images"]["status"] == "confirmed"


def test_served_models_are_logical_flash_1214_and_haiku() -> None:
    doc = _manifest()
    assert doc["discovery"]["static"] == ["deepseek-v4.1-flash-1214", "deepseek-v4.1-flash", "claude-haiku-5-5"]
    assert set(doc["models_overrides"]) == {"deepseek-v4.1-flash-1214", "deepseek-v4.1-flash", "claude-haiku-5-5"}
    assert set(doc["family_rule"]["exact_map"]) == {"deepseek-v4.1-flash-1214", "deepseek-v4.1-flash", "claude-haiku-5-5"}


def test_family_mapping_is_deepseek_and_anthropic() -> None:
    assert _manifest()["family_rule"]["exact_map"] == {
        "deepseek-v4.1-flash-1214": "DeepSeek",
        "deepseek-v4.1-flash": "DeepSeek",
        "claude-haiku-5-5": "Anthropic",
    }


def test_haiku_is_reserve_route_with_openkodo_caps() -> None:
    model = _manifest()["models_overrides"]["claude-haiku-5-5"]
    assert model["route_weight"] == 0
    assert model["efforts"] == ["off", "low", "medium", "high"]
    assert model["default_effort"] == "low"
    assert model["context_window"] == 1000000
    assert model["max_tokens"] == 64000
    assert model["input"] == ["text"]


def test_fleet_haiku_routes_include_openkodo_reserve() -> None:
    routes = {
        r["backend"]: (r["weight"], r["priority"], r["max_tokens"])
        for r in _model(_fleet(), "claude-haiku-5-5")["routing"]["routes"]
    }
    assert routes == {
        "opencode-go-claude": (100, 10, 128000),
        "claude-p": (0, 15, 128000),
        "openkodo": (0, 20, 64000),
    }


def test_logical_flash_is_primary_and_maps_upstream_to_1214() -> None:
    model = _manifest()["models_overrides"]["deepseek-v4.1-flash"]
    assert model["upstream_model"] == "deepseek-v4.1-flash-1214"
    assert model["route_weight"] == 100
    assert model["route_priority"] == 3
    assert model["efforts"] == ["off", "low", "high", "max"]
    assert model["default_effort"] == "high"
    assert model["context_window"] == 1000000
    assert model["max_tokens"] == 65536
    assert model["input"] == ["text"]
    assert model["images"] == {"status": "unverified"}


def test_off_effort_maps_to_none() -> None:
    params = _manifest()["params"]
    assert params["effort_field"] == "reasoning_effort"
    assert params["effort_map"] == {"off": {"reasoning_effort": "none"}}
    assert "none" not in _manifest()["models_overrides"]["deepseek-v4.1-flash-1214"]["efforts"]


def test_quota_numbers_are_declared() -> None:
    limits = _manifest()["limits"]
    assert limits["max_concurrent"] == 8
    assert limits["quota_group"] == PROVIDER
    assert limits["timeout_s"] == 600


def _model(doc: dict[str, Any], model_id: str) -> dict[str, Any]:
    models = doc["models"]
    if isinstance(models, dict):
        return models[model_id]
    for item in models:
        if isinstance(item, dict) and item.get("id") == model_id:
            return item
    raise AssertionError(f"model {model_id} missing in fleet.json")


def test_fleet_1214_routes_to_openkodo() -> None:
    model = _model(_fleet(), "deepseek-v4.1-flash-1214")
    assert model["backend"] == PROVIDER


def test_fleet_1214_aliases_point_to_openkodo() -> None:
    aliases = _fleet()["aliases"]
    for effort in ("off", "low", "high", "max"):
        alias = aliases[f"deepseek-v4.1-flash-1214-{effort}"]
        assert alias["backend"] == PROVIDER
        assert alias["backend_id"] == "deepseek-v4.1-flash-1214"
        assert alias["effort"] == effort


def test_fleet_logical_flash_primary_is_openkodo_with_opencode_go_reserve() -> None:
    from core.transport_routing import route_order

    fleet = _fleet()
    model = _model(fleet, "deepseek-v4.1-flash")
    assert model["backend"] == PROVIDER
    assert model["upstream_model"] == "deepseek-v4.1-flash-1214"
    assert model["max_tokens"] == 65536
    routes = {r["backend"]: (r["weight"], r["priority"]) for r in model["routing"]["routes"]}
    assert routes == {
        "openkodo": (100, 3),
        "opencode-go": (0, 4),
        "neuralwatt": (0, 5),
    }
    # Каждый резерв обязан нести собственный upstream-ID: иначе merge унаследует 1214 от primary.
    upstream = {r["backend"]: r.get("upstream_model") for r in model["routing"]["routes"]}
    assert upstream == {
        "openkodo": "deepseek-v4.1-flash-1214",
        "opencode-go": "deepseek-v4.1-flash",
        "neuralwatt": "deepseek-v4.1-flash",
    }
    from core.fallback_route_select import _merge_route_entry
    from core.http_post_routing import prepare_route_request

    for route in model["routing"]["routes"]:
        merged = _merge_route_entry(model, route, route["backend"])
        prepared = prepare_route_request({"model": "deepseek-v4.1-flash"}, merged, "deepseek-v4.1-flash")
        assert prepared["model"] == upstream[route["backend"]]
    for seed in (f"order-{i}" for i in range(32)):
        assert list(route_order("deepseek-v4.1-flash", model, seed)) == ["openkodo", "opencode-go", "neuralwatt"]


def test_fleet_existing_models_untouched() -> None:
    fleet = _fleet()
    assert _model(fleet, "claude-haiku-5-5")["backend"] == "opencode-go-claude"
    assert _model(fleet, "minimax-m4")["backend"] == "minimax-plan"
    assert _model(fleet, "gpt-6.1-terra")["backend"] == "codex"


def test_zero_canon_allows_openkodo_georouter_and_blocks_traversal() -> None:
    from core.zero_canon_http import filter_zero_canon_providers

    kept = filter_zero_canon_providers(
        [
            {"backend": PROVIDER, "base_url": OK_URL},
            {"backend": "openkodo-bypass", "base_url": "http://127.0.0.1:10830/openkodo/../sg-openai/v1"},
            {"backend": "openkodo-query", "base_url": f"{OK_URL}?x=1"},
        ],
        "Zero-Canon",
        codex_v2_enabled=True,
    )
    assert [p["backend"] for p in kept] == [PROVIDER]


def test_manifest_and_fleet_disable_nonstream_via_stream() -> None:
    doc = _manifest()
    assert doc["params"]["nonstream_via_stream"] is False
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    params = fleet["backends"][PROVIDER]["params"]
    assert params["nonstream_via_stream"] is False


def test_manifest_and_fleet_strip_client_cache_control() -> None:
    assert _manifest()["params"]["cache_control_strategy"] == "strip_client"
    params = _fleet()["backends"][PROVIDER]["params"]
    assert params["cache_control_strategy"] == "strip_client"


def test_backend_via_stream_disabled_matrix() -> None:
    from core.liveness_signals import backend_via_stream_disabled

    assert backend_via_stream_disabled({"params": {"nonstream_via_stream": False}}) is True
    assert backend_via_stream_disabled({"params": {"nonstream_via_stream": True}}) is False
    assert backend_via_stream_disabled({"params": {}}) is False
    assert backend_via_stream_disabled({}) is False
    assert backend_via_stream_disabled(None) is False
    assert backend_via_stream_disabled(["not", "a", "mapping"]) is False


def test_internal_stream_requested_optout_overrides_flag(monkeypatch: Any) -> None:
    from core.liveness_signals import internal_stream_requested

    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "true")
    path = "/v1/chat/completions"
    request = {"messages": []}

    assert internal_stream_requested(path, request, None) is True
    assert internal_stream_requested(path, request, {"params": {"nonstream_via_stream": False}}) is False
    assert internal_stream_requested(path, request, {"params": {"nonstream_via_stream": True}}) is True
    assert internal_stream_requested(path, {"stream": True}, {"params": {"nonstream_via_stream": False}}) is False


def test_serialize_sidecar_params_carries_nonstream_via_stream() -> None:
    from types import SimpleNamespace

    from core.backend_params import serialize_sidecar_params

    base: dict[str, Any] = {
        "effort_field": "reasoning_effort",
        "effort_map": {},
        "adaptive_whitelist": [],
        "strip_always": [],
        "tool_emulation": True,
    }
    with_opt = serialize_sidecar_params(SimpleNamespace(**base, nonstream_via_stream=False))
    assert with_opt["nonstream_via_stream"] is False
    without_opt = serialize_sidecar_params(SimpleNamespace(**base))
    assert "nonstream_via_stream" not in without_opt
