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


def test_only_1214_is_served() -> None:
    doc = _manifest()
    assert doc["discovery"]["static"] == ["deepseek-v4.1-flash-1214"]
    assert set(doc["models_overrides"]) == {"deepseek-v4.1-flash-1214"}
    assert set(doc["family_rule"]["exact_map"]) == {"deepseek-v4.1-flash-1214"}


def test_family_mapping_is_deepseek() -> None:
    assert _manifest()["family_rule"]["exact_map"] == {
        "deepseek-v4.1-flash-1214": "DeepSeek",
    }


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


def test_fleet_existing_models_untouched() -> None:
    fleet = _fleet()
    assert _model(fleet, "claude-haiku-5-5")["backend"] == "claude-p"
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
