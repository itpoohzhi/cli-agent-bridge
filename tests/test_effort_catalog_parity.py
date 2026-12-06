"""Check effort parity between the public and AGY executor catalogs."""

import importlib
import json
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_BRIDGE = _ROOT / "bridges" / "agy-bridge"
for _path in (_ROOT, _BRIDGE, _BRIDGE / "src"):
    if str(_path) not in sys.path:
        sys.path.append(str(_path))

_effort = importlib.import_module("agy_runtime.effort_capability")


def _load_models(path):
    with path.open(encoding="utf-8") as stream:
        catalog = json.load(stream)

    models = catalog["models"] if isinstance(catalog, dict) else catalog
    if isinstance(models, dict):
        assert all(isinstance(item, dict) for item in models.values())
        return models

    assert isinstance(models, list), f"Invalid model catalog: {path}"
    indexed = {}
    for item in models:
        assert isinstance(item, dict), f"Invalid model entry: {path}"
        name = next(
            (
                item[key]
                for key in ("id", "name", "model", "model_id")
                if key in item
            ),
            None,
        )
        assert isinstance(name, str), f"Missing model identifier: {path}"
        assert name not in indexed, f"Duplicate model identifier: {name}"
        indexed[name] = item
    return indexed


def _outcome_field(outcome, name):
    if isinstance(outcome, Mapping):
        return outcome[name]
    return getattr(outcome, name)


def _assert_model_parity(fleet_item, agy_item):
    if "effort_supported" in agy_item:
        assert type(agy_item["effort_supported"]) is bool, (
            "effort_supported must be a bool"
        )

    levels = set(fleet_item["efforts"]) | {fleet_item["default_effort"]}
    for level in levels:
        _effort.resolve_request(level, agy_item)

        if agy_item.get("effort_supported") is False:
            cli_level = _effort.cli_effort(agy_item, level)
            assert cli_level == "off"
            assert _effort.effort_cli_args(cli_level) == []

            outcome = _effort.build_effort_outcome(
                level,
                logical=level,
                source="request",
                cli_supported=False,
            )
            assert _outcome_field(outcome, "stripped") is True
            assert _outcome_field(outcome, "degraded") is True


def test_effort_catalog_parity():
    fleet_models = _load_models(_ROOT / "fleet.json")
    agy_models = _load_models(_BRIDGE / "fleet.json")
    checked = 0

    for name, fleet_item in fleet_models.items():
        if fleet_item.get("backend") != "agy" or name not in agy_models:
            continue

        try:
            _assert_model_parity(fleet_item, agy_models[name])
        except Exception as exc:
            raise AssertionError(f"Effort catalog parity failed for {name}") from exc
        checked += 1

    assert checked > 0, "No shared AGY models were checked"


def test_effort_catalog_parity_rejects_string_false():
    fleet_item = {
        "backend": "agy",
        "efforts": ["high"],
        "default_effort": "high",
    }
    agy_item = {"effort_supported": "false"}

    with pytest.raises((AssertionError, TypeError, ValueError)):
        _assert_model_parity(fleet_item, agy_item)


def test_dynamic_config_model_default_effort(tmp_path):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(
        '{"default_efforts": {"m1": "high"}, "default_effort": "low"}',
        encoding="utf-8",
    )

    assert _effort.apply_request_effort(
        {},
        "m1",
        {"efforts": ["low", "high"], "default_effort": "low"},
        dynamic_config_path=cfg,
    ) == ("high", "default", None)


def test_log_fields_empty_mapping():
    assert _effort.log_fields({}) == ""


def test_response_headers_mapping_and_disabled_headers(monkeypatch):
    monkeypatch.setenv("AGY_BRIDGE_EXPOSE_EFFORT_HEADERS", "1")
    out = _effort.build_effort_outcome(
        "high", logical="high", source="request", cli_supported=True
    )

    assert _effort.response_headers({"outcome": out}) == {
        "X-Effort-Requested": "high",
        "X-Effort-Effective": "high",
        "X-Effort-Stripped": "false",
        "X-Effort-Degraded": "false",
    }
    assert _effort.response_headers({}) == {}
    monkeypatch.delenv("AGY_BRIDGE_EXPOSE_EFFORT_HEADERS", raising=False)
    assert _effort.response_headers(
        {"outcome": out, "expose_effort_headers": False}
    ) == {}

    monkeypatch.setenv("AGY_BRIDGE_EXPOSE_EFFORT_HEADERS", "0")
    assert _effort.response_headers({"outcome": out}) == {}
