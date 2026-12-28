"""Контракты провайдера opendesign (OpenDesign, amr-link.open-design.ai) без сети и чтения ключей."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "opendesign"
OD_URL = "http://127.0.0.1:10830/opendesign/v1"


def _manifest() -> dict[str, Any]:
    doc = yaml.safe_load((ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _fleet() -> dict[str, Any]:
    doc = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _model(doc: dict[str, Any], model_id: str) -> dict[str, Any]:
    models = doc["models"]
    if isinstance(models, dict):
        return models[model_id]
    for item in models:
        if isinstance(item, dict) and item.get("id") == model_id:
            return item
    raise AssertionError(f"model {model_id} missing in fleet.json")


def test_manifest_shape_is_loopback_passthrough() -> None:
    doc = _manifest()
    assert doc["manifest_version"] == 1
    assert doc["provider_id"] == PROVIDER
    assert doc["kind"] == "passthrough"
    assert doc["enabled"] is True
    assert doc["routing"]["weight"] == 100
    assert doc["transport"]["bridge"]["base_url"] == OD_URL
    assert doc["allow_base_url"] == [
        {"scheme": "http", "host": "127.0.0.1", "port": 10830, "path_prefix": "/opendesign"}
    ]


def test_manifest_points_key_at_file_not_literal() -> None:
    http = _manifest()["transport"]["direct"]["http"]
    assert http["api_key_ref"] == {"fallback_file": "~/.config/opencode/opendesign.key"}
    assert "api_key" not in http


def test_served_model_and_family_mapping() -> None:
    doc = _manifest()
    assert doc["discovery"]["static"] == ["kimi-k3.2-flash"]
    assert doc["family_rule"]["exact_map"] == {"kimi-k3.2-flash": "Moonshot"}
    model = doc["models_overrides"]["kimi-k3.2-flash"]
    assert model["efforts"] == ["off", "low", "medium", "high", "max"]
    assert "none" not in model["efforts"]
    assert model["default_effort"] == "low"
    assert model["context_window"] == 1048000
    assert model["max_tokens"] == 32000
    assert model["input"] == ["text"]
    assert model["images"] == {"status": "unverified"}


def test_off_effort_maps_to_none() -> None:
    params = _manifest()["params"]
    assert params["effort_field"] == "reasoning_effort"
    assert params["effort_map"] == {"off": {"reasoning_effort": "none"}}


def test_quota_numbers_match_opendesign_go_floor() -> None:
    limits = _manifest()["limits"]
    assert limits["max_concurrent"] == 4
    assert limits["quota_group"] == PROVIDER
    assert limits["timeout_s"] == 600


def test_fleet_routes_and_aliases_point_to_opendesign() -> None:
    fleet = _fleet()
    model = _model(fleet, "kimi-k3.2-flash")
    assert model["backend"] == PROVIDER
    aliases = fleet["aliases"]
    for effort in ("off", "low", "medium", "high", "max"):
        alias = aliases[f"kimi-k3.2-flash-{effort}"]
        assert alias["backend"] == PROVIDER
        assert alias["backend_id"] == "kimi-k3.2-flash"
        assert alias["effort"] == effort


def test_zero_canon_allows_opendesign_georouter_and_blocks_traversal() -> None:
    from core.zero_canon_http import filter_zero_canon_providers

    kept = filter_zero_canon_providers(
        [
            {"backend": PROVIDER, "base_url": OD_URL},
            {"backend": "opendesign-bypass", "base_url": "http://127.0.0.1:10830/opendesign/../sg-openai/v1"},
            {"backend": "opendesign-query", "base_url": f"{OD_URL}?x=1"},
            {"backend": "opendesign-sibling", "base_url": "http://127.0.0.1:10830/opendesign-evil/v1"},
            {"backend": "opendesign-direct", "base_url": "https://amr-link.open-design.ai/v1"},
        ],
        "Zero-Canon",
        codex_v2_enabled=True,
    )
    assert [p["backend"] for p in kept] == [PROVIDER]


def test_external_review_profile_header_not_forwarded() -> None:
    from core.subbridge_zero_canon import should_forward_review_profile

    assert should_forward_review_profile("/opendesign/v1/chat/completions", "") is False
    assert should_forward_review_profile("/opendesign/v1/chat/completions", "external") is False
