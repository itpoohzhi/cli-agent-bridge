"""Контрактные тесты каталога и модальностей Google Gemini Helium."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from core.model_modalities import MULTIMODAL_MODELS, model_modalities, supports_images

ROOT = Path(__file__).resolve().parents[1]


def _load_yaml(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def _load_json(rel: str) -> dict:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def test_model_modalities_include_gemini_helium() -> None:
    assert "gemini-helium" in MULTIMODAL_MODELS
    for mid in ("gemini-helium", "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh"):
        assert supports_images(model_id=mid) is True
        assert model_modalities(model_id=mid) == ["text", "image"]


def test_provider_and_bridge_fleet_include_gemini_helium() -> None:
    doc = _load_yaml("providers.d/agy.yaml")
    assert "gemini-helium" in doc["discovery"]["static"]
    helium = doc["models_overrides"]["gemini-helium"]
    assert helium["efforts"] == ["low", "medium", "high", "xhigh"]
    assert helium["default_effort"] == "high"
    assert helium["context_window"] == 1048576
    assert helium["max_tokens"] == 65536
    assert "image" in helium["input"]
    assert helium["images"]["proof"]["formats"] == ["image/png", "image/jpeg", "image/gif", "image/webp"]
    assert helium["images"]["proof"]["efforts_proven"] == ["low", "medium", "high", "xhigh"]

    aliases_yaml = _load_yaml("providers.d/_fleet.yaml")["aliases"]
    for effort in ("low", "medium", "high", "xhigh"):
        assert aliases_yaml[f"gemini-helium-{effort}"] == {
            "backend_id": "gemini-helium",
            "backend": "agy",
            "effort": effort,
        }

    bridge = _load_json("bridges/agy-bridge/fleet.json")
    assert bridge["models"][0]["id"] == "gemini-4-hydrogen"
    by_id = {m["id"]: m for m in bridge["models"]}
    bm = by_id["gemini-helium"]
    assert bm["efforts"] == ["low", "medium", "high", "xhigh"]
    assert bm["images"]["status"] == "confirmed"
    assert bm["images"]["method"] == "workspace-read"
    assert bm["images"]["proof"]["efforts_proven"] == ["low", "medium", "high", "xhigh"]
    assert bm["images"]["proof"]["agy_binary_sha256"] == "9889c696113f356c7e76061a569c38a992d375c55b611a27b4081a3f8ca74a4f"


def test_compiled_fleet_and_lock_include_gemini_helium() -> None:
    compiled = _load_json("fleet.json")
    models = {m["id"]: m for m in compiled["models"]}
    assert "gemini-helium" in models
    h = models["gemini-helium"]
    assert h["backend"] == "agy"
    assert h["efforts"] == ["low", "medium", "high", "xhigh"]
    assert h["default_effort"] == "high"
    assert compiled["aliases"]["gemini-helium-xhigh"] == {
        "backend_id": "gemini-helium",
        "backend": "agy",
        "effort": "xhigh",
    }
    lock = _load_json("catalog.lock.json")["models"]
    assert lock["gemini-helium"]["provider"] == "agy"
