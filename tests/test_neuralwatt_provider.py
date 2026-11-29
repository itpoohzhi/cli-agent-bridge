"""Targeted tests for neuralwatt (Standard non-flex) provider manifest and 100% routing priority."""
from __future__ import annotations

import json
from pathlib import Path

from adapters import ADAPTER_KINDS
from core.fleet_compiler import compile_from_disk
from core.provider_manifest import load_manifests, providers_dir
from core.transport_routing import route_order

ROOT = Path(__file__).resolve().parents[1]


def test_neuralwatt_standard_manifest_loaded_and_valid() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    by_id = {m.provider_id: m for m in loaded.manifests}
    assert "neuralwatt" in by_id
    assert "neuralwatt-flex" in by_id  # flex transport stays intact
    m = by_id["neuralwatt"]
    assert m.kind == "passthrough"
    assert m.enabled is True
    assert m.priority == 5
    assert m.routing.weight == 100
    assert m.owned_by == "neuralwatt"
    assert m.limits.max_concurrent == 5
    assert m.limits.quota_group == "neuralwatt"
    assert m.limits.timeout_s == 900
    # Единый активный OpenCode Go остаётся включённым failover-резервом (weight 0)
    assert by_id["opencode-go"].enabled is True
    assert by_id["opencode-go"].routing.weight == 0
    assert by_id["opencode-go-sub1"].enabled is False
    assert by_id["opencode-go-sub1"].routing.weight == 0
    assert by_id["opencode-go-sub2"].enabled is False
    assert by_id["opencode-go-sub2"].routing.weight == 0


def test_neuralwatt_standard_100_percent_routing_and_failover_order() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert "neuralwatt" in fleet["backends"]
    assert "neuralwatt-flex" in fleet["backends"]
    backend = fleet["backends"]["neuralwatt"]
    assert backend["base_url"] == "http://127.0.0.1:10830/neuralwatt/v1"
    assert backend["api_key_env"] == "NEURALWATT_API_KEY"
    assert backend["max_concurrent"] == 5

    models_by_id = {m["id"]: m for m in fleet["models"]}
    ds = models_by_id["deepseek-v4.1-flash"]
    assert ds["backend"] == "neuralwatt"
    assert ds["name"] == "DeepSeek V4.1 Flash (NeuralWatt)"
    assert ds["efforts"] == ["off", "low", "high", "xhigh", "max"]
    assert ds["default_effort"] == "high"
    assert ds["context_window"] == 1048560
    assert ds["max_tokens"] == 393216

    routes = {r["backend"]: (r["weight"], r["priority"]) for r in ds["routing"]["routes"]}
    assert routes == {
        "neuralwatt": (100, 5),
        "opencode-go": (0, 10),
        "deepseek-direct": (0, 20),
    }
    for i in range(100):
        order = list(route_order("deepseek-v4.1-flash", ds, f"seed-{i}"))
        assert order == ["neuralwatt", "opencode-go", "deepseek-direct"]

    # Новые модели NeuralWatt Standard и Flex
    assert models_by_id["glm-5.3-flash"]["backend"] == "neuralwatt"
    assert models_by_id["kimi-k3.1-pro-flex"]["backend"] == "neuralwatt-flex"
    assert models_by_id["deepseek-v4.1-flash-flex"]["backend"] == "neuralwatt-flex"
    assert models_by_id["glm-5.3-flex"]["backend"] == "neuralwatt-flex"
    assert models_by_id["mimo-v2.6-pro-flex"]["backend"] == "neuralwatt-flex"


def test_compile_from_disk_accepts_neuralwatt_and_flex_together() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    assert "neuralwatt" not in res.rejected_providers
    assert "neuralwatt-flex" not in res.rejected_providers
    assert "neuralwatt" in res.fleet["backends"]
    assert "neuralwatt-flex" in res.fleet["backends"]
    ds_entry = next(m for m in res.fleet["models"] if m["id"] == "deepseek-v4.1-flash")
    assert ds_entry["backend"] == "neuralwatt"


def test_deepseek_public_card_advertises_393216_and_xhigh_without_internal_gate() -> None:
    import server

    assert "deepseek-v4.1-flash" not in server.INTERNAL_MODEL_IDS
    assert "deepseek-v4.1-flash-free" in server.INTERNAL_MODEL_IDS
    card = next(c for c in server._build_models_list() if c["id"] == "deepseek-v4.1-flash")
    assert card["max_output_tokens"] == 393216
    fields = server.resolve_model_effort_fields("deepseek-v4.1-flash", server._effort_specs())
    assert fields is not None
    assert tuple(fields.supported_efforts) == ("off", "low", "high", "xhigh", "max")
    assert server._resolve_model_alias("deepseek-v4.1-flash-xhigh", server.FLEET["models"]) == (
        "deepseek-v4.1-flash",
        "xhigh",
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

    # Reasoning off preserves temperature=0.0
    kept_off = strip_zero_temperature_for_reasoning(
        {"model": "deepseek-v4.1-flash", "reasoning_effort": "none", "temperature": 0.0},
        "deepseek-v4.1-flash",
        logical_effort="off",
    )
    assert kept_off["temperature"] == 0.0

    # Other models untouched
    kept_other = strip_zero_temperature_for_reasoning(
        {"model": "gpt-6.1-sol", "reasoning_effort": "high", "temperature": 0.0},
        "gpt-6.1-sol",
        logical_effort="high",
    )
    assert kept_other["temperature"] == 0.0
