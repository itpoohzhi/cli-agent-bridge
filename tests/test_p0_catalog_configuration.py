"""REQ-004 (W1-J): configuration regression tests for the AGY catalogs."""

from __future__ import annotations

import importlib
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
AGY_YAML = ROOT / "providers.d" / "agy.yaml"
FLEET_JSON = ROOT / "bridges" / "agy-bridge" / "fleet.json"
BRIDGE_DIR = ROOT / "bridges" / "agy-bridge"
ENV_FLAG = "AGY_BRIDGE_EFFORT_REJECT_FALLBACK_ENABLED"

REMOVED = ("gemini-3.8-flash", "gemini-3.8-flash-agy")
HYDROGEN = "gemini-4-hydrogen"
HYDROGEN_EFFORTS = ["low", "medium", "high", "xhigh"]
ORCHESTRATORS = (
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-argon",
    "gemini-pro-orchestrator-neon",
)


def _find_key(node: Any, key: str) -> Any:
    """Recursively locate the first value stored under ``key``."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def _entry_id(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in ("id", "model", "name"):
            if isinstance(entry.get(key), str):
                return entry[key]
    return None


def _as_mapping(container: Any) -> dict[str, Any]:
    """Normalize a dict-or-list catalog section to ``{model_id: entry}``."""
    if isinstance(container, dict):
        return {str(k): v for k, v in container.items()}
    result: dict[str, Any] = {}
    for entry in container or []:
        model_id = _entry_id(entry)
        if model_id is not None:
            result[model_id] = entry
    return result


@pytest.fixture(scope="module")
def agy_config() -> dict[str, Any]:
    data = yaml.safe_load(AGY_YAML.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def static_models(agy_config: dict[str, Any]) -> dict[str, Any]:
    discovery = agy_config.get("discovery")
    assert isinstance(discovery, dict), "discovery section missing"
    return _as_mapping(discovery.get("static"))


@pytest.fixture(scope="module")
def overrides(agy_config: dict[str, Any]) -> dict[str, Any]:
    section = _find_key(agy_config, "models_overrides")
    assert section, "models_overrides section missing"
    return _as_mapping(section)


@pytest.fixture(scope="module")
def fleet() -> dict[str, Any]:
    data = json.loads(FLEET_JSON.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def fleet_models(fleet: dict[str, Any]) -> dict[str, Any]:
    return _as_mapping(fleet.get("models"))


# --------------------------------------------------------------------------
# providers.d/agy.yaml
# --------------------------------------------------------------------------


@pytest.mark.parametrize("model_id", REMOVED)
def test_removed_models_absent_from_static_discovery(
    static_models: dict[str, Any], model_id: str
) -> None:
    assert model_id not in static_models


@pytest.mark.parametrize("model_id", REMOVED)
def test_removed_models_absent_from_overrides(
    overrides: dict[str, Any], model_id: str
) -> None:
    assert model_id not in overrides


def test_hydrogen_present_in_static_discovery(static_models: dict[str, Any]) -> None:
    assert HYDROGEN in static_models
    entry = static_models[HYDROGEN]
    if isinstance(entry, dict) and "efforts" in entry:
        assert entry["efforts"] == HYDROGEN_EFFORTS


def test_hydrogen_override_efforts(overrides: dict[str, Any]) -> None:
    assert HYDROGEN in overrides
    assert overrides[HYDROGEN]["efforts"] == HYDROGEN_EFFORTS


@pytest.mark.parametrize("model_id", ORCHESTRATORS)
def test_yaml_orchestrators_effort_off(
    overrides: dict[str, Any], model_id: str
) -> None:
    assert model_id in overrides
    assert overrides[model_id]["efforts"] == ["off"]
    assert overrides[model_id]["default_effort"] == "off"


# --------------------------------------------------------------------------
# bridges/agy-bridge/fleet.json
# --------------------------------------------------------------------------


def test_fleet_default_model_is_hydrogen(fleet: dict[str, Any]) -> None:
    assert fleet["default_model"] == HYDROGEN
    assert fleet["default_model"] != "gemini-3.8-flash"


def test_fleet_has_no_removed_flash_model(fleet_models: dict[str, Any]) -> None:
    assert "gemini-3.8-flash" not in fleet_models


@pytest.mark.parametrize("model_id", ORCHESTRATORS)
def test_fleet_orchestrators_effort_off(
    fleet_models: dict[str, Any], model_id: str
) -> None:
    assert model_id in fleet_models
    assert fleet_models[model_id]["efforts"] == ["off"]
    assert fleet_models[model_id]["default_effort"] == "off"


# --------------------------------------------------------------------------
# agy_runtime/effort_reject_fallback.py
# --------------------------------------------------------------------------


@pytest.fixture
def fallback_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(BRIDGE_DIR))
    for name in [n for n in sys.modules if n == "agy_runtime" or n.startswith("agy_runtime.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module("agy_runtime.effort_reject_fallback")


def test_effort_reject_fallback_disabled_by_default(
    fallback_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_FLAG, raising=False)
    assert fallback_module.is_effort_reject_fallback_enabled() is False


def test_preflight_requires_scope(fallback_module: Any) -> None:
    func = fallback_module.preflight_agy_request
    params = inspect.signature(func).parameters
    assert "scope" in params
    assert params["scope"].default is inspect.Parameter.empty
    kwargs = {
        name: None
        for name, param in params.items()
        if name != "scope"
        and param.default is inspect.Parameter.empty
        and param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    }
    with pytest.raises(TypeError):
        func(**kwargs)
