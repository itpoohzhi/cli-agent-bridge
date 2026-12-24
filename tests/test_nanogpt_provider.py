"""Контракты провайдера nanogpt (NanoGPT Pro) без сети и чтения ключей."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "nanogpt"
BASE_URL = "http://127.0.0.1:10830/nanogpt/v1"
DEEPSEEK = "deepseek/deepseek-v4.1-flash-1214-uncensored"
GLM54 = "z-ai/glm-5.4"
GLM53FU = "z-ai/glm-5.3-flash-uncensored"
MODELS = (DEEPSEEK, GLM54, GLM53FU)
# Секретоподобный литерал: длинный токен без пробелов, начинающийся с типовых префиксов ключей.
_SECRET_LIKE = re.compile(r"\b(sk|key|tok)-[A-Za-z0-9]{16,}")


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
    assert doc["owned_by"] == PROVIDER
    assert doc["transport"]["bridge"]["base_url"] == BASE_URL
    assert doc["allow_base_url"] == [
        {"scheme": "http", "host": "127.0.0.1", "port": 10830, "path_prefix": "/nanogpt/v1"}
    ]


def test_key_comes_from_env_not_literal() -> None:
    doc = _manifest()
    bridge = doc["transport"]["bridge"]
    assert bridge["api_key_env"] == "NANOGPT_API_KEY"
    assert "api_key" not in bridge
    raw = (ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text(encoding="utf-8")
    assert _SECRET_LIKE.search(raw) is None


def test_three_models_are_declared() -> None:
    doc = _manifest()
    assert doc["discovery"]["method"] == "static"
    assert doc["discovery"]["static"] == list(MODELS)
    assert set(doc["models_overrides"]) == set(MODELS)


def test_family_mapping() -> None:
    exact = _manifest()["family_rule"]["exact_map"]
    assert exact == {DEEPSEEK: "DeepSeek", GLM54: "Z.ai", GLM53FU: "Z.ai"}


def test_model_limits_and_efforts() -> None:
    models = _manifest()["models_overrides"]
    deepseek = models[DEEPSEEK]
    assert deepseek["efforts"] == ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
    assert deepseek["default_effort"] == "high"
    assert deepseek["context_window"] == 1048576
    assert deepseek["max_tokens"] == 256000
    assert deepseek["input"] == ["text", "image"]

    for mid, max_tokens in ((GLM54, 131072), (GLM53FU, 32768)):
        model = models[mid]
        assert model["efforts"] == ["low", "high", "max"]
        assert "off" not in model["efforts"]
        assert model["default_effort"] == "high"
        assert model["context_window"] == 1048576
        assert model["max_tokens"] == max_tokens
        assert model["input"] == ["text", "image"]


def test_images_confirmed_with_proof() -> None:
    models = _manifest()["models_overrides"]
    for mid in MODELS:
        images = models[mid]["images"]
        assert images["status"] == "confirmed"
        assert images["method"] == "passthrough-image-url"
        proof = images["proof"]
        assert proof["method"] == "passthrough-image-url"
        assert proof["impl_version"] == 1
        assert "image/png" in proof["formats"]
        assert proof["efforts_proven"] == ["high"]


def test_effort_map_sends_none_for_off() -> None:
    params = _manifest()["params"]
    assert params["effort_field"] == "reasoning_effort"
    assert params["effort_map"] == {"off": {"reasoning_effort": "none"}}
    assert params["adaptive_whitelist"] == ["reasoning_effort"]


def test_quota_numbers_are_declared() -> None:
    limits = _manifest()["limits"]
    assert limits["max_concurrent"] == 8
    assert limits["quota_group"] == PROVIDER
    assert limits["timeout_s"] == 300


def _model(doc: dict[str, Any], model_id: str) -> dict[str, Any]:
    models = doc["models"]
    assert isinstance(models, list)
    for item in models:
        if isinstance(item, dict) and item.get("id") == model_id:
            return cast(dict[str, Any], item)
    raise AssertionError(f"model {model_id} missing in fleet.json")


def test_fleet_contains_three_nanogpt_models() -> None:
    fleet = _fleet()
    for mid in MODELS:
        model = _model(fleet, mid)
        assert model["backend"] == PROVIDER
        assert model["context_window"] == 1048576
        assert model["images"]["status"] == "confirmed"
    assert _model(fleet, DEEPSEEK)["max_tokens"] == 256000
    assert _model(fleet, GLM54)["max_tokens"] == 131072
    assert _model(fleet, GLM53FU)["max_tokens"] == 32768
