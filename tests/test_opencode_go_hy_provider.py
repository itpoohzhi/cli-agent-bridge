"""Контракты hy4-flash (OpenCode Go) без сети и чтения ключей."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import PassthroughAdapter
from core import passthrough_effort_map as effort
from core.provider_manifest import validate_manifest

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "opencode-go-hy"
GO_URL = "http://127.0.0.1:10830/go/v1"


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return yaml.safe_load((ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def fleet() -> dict[str, Any]:
    return json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))


def test_hy_manifest_contract(manifest: dict[str, Any]) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "providers.d/_schema/provider-manifest.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(manifest)
    result = validate_manifest(manifest, ADAPTER_KINDS, filename=f"{PROVIDER}.yaml")
    assert result.ok, result.errors
    assert manifest["provider_id"] == PROVIDER
    assert manifest["params"] == {
        "effort_field": "reasoning_effort",
        "effort_map": {"off": {"reasoning_effort": "none"}},
        "adaptive_whitelist": ["reasoning_effort"],
        "strip_always": ["thinking"],
    }
    model = manifest["models_overrides"]["hy4-flash"]
    assert model["efforts"] == ["off", "high"]
    assert "low" not in model["efforts"]
    assert "none" not in model["efforts"]
    assert model["default_effort"] == "off"
    assert (model["context_window"], model["max_tokens"]) == (1048576, 65536)
    assert model["input"] == ["text"]
    assert model["images"]["status"] == "unsupported"
    assert manifest["failover"]["pool"] == "opencode-go"


def test_hy_off_patch_and_subq15_manifest(fleet: dict[str, Any]) -> None:
    adapter = PassthroughAdapter(PROVIDER, fleet["backends"][PROVIDER], lambda: {})
    try:
        assert effort.resolve_provider_off_patch(adapter, PROVIDER) == {"reasoning_effort": "none"}
        prepared = {"model": "hy4-flash", "reasoning_effort": "high", "thinking": {"type": "disabled"}}
        patched = effort.apply_prepared_off_patch(
            prepared, {"reasoning_effort": "off"}, None, adapter, PROVIDER,
        )
        assert patched == {"model": "hy4-flash", "reasoning_effort": "none"}
    finally:
        adapter.shutdown()

    subq = yaml.safe_load((ROOT / "providers.d/opencode-go-subq.yaml").read_text(encoding="utf-8"))
    assert "subq-savant-1.5" in subq["discovery"]["static"]
    assert subq["family_rule"]["exact_map"]["subq-savant-1.5"] == "SubQ"
    ov = subq["models_overrides"]["subq-savant-1.5"]
    assert ov["efforts"] == ["low", "high", "max"]
    assert ov["default_effort"] == "low"
    assert ov["context_window"] == 4194304
    assert ov["images"]["status"] == "unsupported"
