"""Контракты провайдера minimax-plan (M Plan) без сети и чтения ключей."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "minimax-plan"
PLAN_URL = "http://127.0.0.1:10830/minimax-plan/v1"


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
    assert doc["transport"]["bridge"]["base_url"] == PLAN_URL
    assert doc["allow_base_url"] == [
        {"scheme": "http", "host": "127.0.0.1", "port": 10830, "path_prefix": "/minimax-plan"}
    ]


def test_manifest_points_key_at_file_not_literal() -> None:
    http = _manifest()["transport"]["direct"]["http"]
    ref = http["api_key_ref"]
    assert ref == {"fallback_file": "~/.config/opencode/minimax-plan.key"}
    assert "api_key" not in http


def test_model_limits_and_efforts() -> None:
    model = _manifest()["models_overrides"]["minimax-m4"]
    assert model["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert "off" not in model["efforts"]
    assert model["default_effort"] == "high"
    assert model["context_window"] == 1000000
    assert model["max_tokens"] == 262144


def test_family_mapping_is_minimax() -> None:
    assert _manifest()["family_rule"]["exact_map"] == {"minimax-m4": "MiniMax"}


def _model(doc: dict[str, Any], model_id: str) -> dict[str, Any]:
    models = doc["models"]
    if isinstance(models, dict):
        return models[model_id]
    for item in models:
        if isinstance(item, dict) and item.get("id") == model_id:
            return item
    raise AssertionError(f"model {model_id} missing in fleet.json")


def test_fleet_routing_prefers_plan_and_keeps_qoder_as_zero_weight_reserve() -> None:
    model = _model(_fleet(), "minimax-m4")
    routes = {route["backend"]: route for route in model["routing"]["routes"]}
    assert routes[PROVIDER]["weight"] == 100
    assert routes[PROVIDER]["priority"] == 10
    assert routes["qoder-acp"]["weight"] == 0
    assert routes["qoder-acp"]["priority"] == 20
    assert model["routing"]["legacy_backend"] == PROVIDER


def test_fleet_minimax_aliases_point_to_minimax_plan() -> None:
    aliases = cast(dict[str, dict[str, str]], _fleet()["aliases"])
    for effort in ("low", "medium", "high", "xhigh", "max"):
        alias = aliases[f"minimax-m4-{effort}"]
        assert alias["backend"] == PROVIDER
        assert alias["backend_id"] == "minimax-m4"
        assert alias["effort"] == effort


def test_quota_numbers_are_declared() -> None:
    limits = _manifest()["limits"]
    assert limits["max_concurrent"] == 8
    assert limits["quota_group"] == PROVIDER
    assert limits["timeout_s"] == 600
