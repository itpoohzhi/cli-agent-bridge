"""Targeted tests for Alibaba DashScope International (SG proxy /sg-qwen) manifests and 4-key failover."""
from __future__ import annotations

import json
from pathlib import Path

from adapters import ADAPTER_KINDS
from core.fleet_compiler import compile_from_disk
from core.provider_manifest import load_manifests, providers_dir
from core.routing_weights_domain import WeightsOverrideDoc, apply_weight_overrides
from core.transport_routing import route_order

ROOT = Path(__file__).resolve().parents[1]
DASHSCOPE_PROVIDERS = (
    "dashscope-intl",
    "dashscope-intl-k2",
    "dashscope-intl-k3",
    "dashscope-intl-k4",
)


def test_dashscope_intl_manifests_loaded_and_valid() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    assert dict(loaded.rejected_providers) == {}
    by_id = {m.provider_id: m for m in loaded.manifests}
    for idx, pid in enumerate(DASHSCOPE_PROVIDERS):
        assert pid in by_id
        m = by_id[pid]
        assert m.kind == "passthrough"
        assert m.enabled is True
        assert m.owned_by == "dashscope-intl"
        assert m.priority == 10 + idx
        assert m.routing.weight == 0
        assert m.limits.max_concurrent == 20
        assert m.limits.quota_group == pid
        assert m.limits.timeout_s == 300
        assert m.transport.bridge is not None
        assert m.transport.bridge.base_url == "http://127.0.0.1:10830/sg-qwen"
        assert m.failover.pool == "dashscope-intl"


def test_dashscope_intl_compiled_fleet_and_4key_failover_order() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    for idx, pid in enumerate(DASHSCOPE_PROVIDERS):
        assert pid in fleet["backends"]
        backend = fleet["backends"][pid]
        assert backend["base_url"] == "http://127.0.0.1:10830/sg-qwen"
        suffix = "" if idx == 0 else f"-k{idx + 1}"
        assert backend["api_key_ref"] == f"file:~/.config/opencode/dashscope-intl{suffix}.key"
        assert backend["max_concurrent"] == 20
        assert backend["failover_pool"] == "dashscope-intl"
        assert 429 in backend["failover_statuses"]

    models_by_id = {m["id"]: m for m in fleet["models"]}
    qwen = models_by_id["qwen4-max"]
    assert qwen["backend"] == "dashscope-intl"
    assert qwen["efforts"] == ["off", "low", "high", "xhigh"]
    assert qwen["default_effort"] == "high"
    assert (qwen["context_window"], qwen["max_tokens"]) == (984000, 65536)

    expected_order = [*DASHSCOPE_PROVIDERS, "qoder-acp"]
    qwen_routes = {r["backend"]: (r["weight"], r["priority"]) for r in qwen["routing"]["routes"]}
    assert qwen_routes == {
        "dashscope-intl": (0, 10),
        "dashscope-intl-k2": (0, 11),
        "dashscope-intl-k3": (0, 12),
        "dashscope-intl-k4": (0, 13),
        "qoder-acp": (0, 20),
    }
    for i in range(25):
        assert list(route_order("qwen4-max", qwen, f"seed-{i}")) == expected_order
    for eff in ("off", "low", "high", "xhigh"):
        assert fleet["aliases"][f"qwen4-max-{eff}"] == {"backend_id": "qwen4-max", "backend": "dashscope-intl", "effort": eff}


def test_provider_zero_overrides_exclude_dashscope_pool(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("BRIDGE_ROUTING_ZERO_WEIGHT_OVERRIDE_EXCLUDE", raising=False)
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "missing-dynamic-config.json"))
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    qwen = next(m for m in fleet["models"] if m["id"] == "qwen4-max")
    overrides = WeightsOverrideDoc(providers=dict.fromkeys(DASHSCOPE_PROVIDERS, 0))
    routing = apply_weight_overrides("qwen4-max", qwen["routing"], overrides)
    assert all(routing["weight_sources"][pid] == "provider-override" for pid in DASHSCOPE_PROVIDERS)
    assert list(route_order("qwen4-max", {**qwen, "routing": routing}, "seed")) == ["qoder-acp"]
    kimi = next(m for m in fleet["models"] if m["id"] == "kimi-k3.1-pro")
    routing = apply_weight_overrides("kimi-k3.1-pro", kimi["routing"], overrides)
    assert list(route_order("kimi-k3.1-pro", {**kimi, "routing": routing}, "seed")) == ["neuralwatt"]


def test_dashscope_intl_kimi_failover_routes_and_aliases() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    kimi = {m["id"]: m for m in fleet["models"]}["kimi-k3.1-pro"]
    assert kimi["backend"] == "neuralwatt"
    assert kimi["efforts"] == ["off", "low", "medium", "high", "xhigh", "max"]
    assert (kimi["default_effort"], kimi["context_window"], kimi["max_tokens"]) == ("high", 1048560, 131072)

    kimi_routes = {r["backend"]: (r["weight"], r["priority"]) for r in kimi["routing"]["routes"]}
    assert kimi_routes == {
        "neuralwatt": (100, 5),
        "dashscope-intl": (0, 10),
        "dashscope-intl-k2": (0, 11),
        "dashscope-intl-k3": (0, 12),
        "dashscope-intl-k4": (0, 13),
    }
    expected = ["neuralwatt", *DASHSCOPE_PROVIDERS]
    for i in range(25):
        assert list(route_order("kimi-k3.1-pro", kimi, f"seed-{i}")) == expected
    for eff in ("off", "low", "medium", "high", "xhigh", "max"):
        assert fleet["aliases"][f"kimi-k3.1-pro-{eff}"] == {"backend_id": "kimi-k3.1-pro", "backend": "neuralwatt", "effort": eff}


def test_compile_from_disk_accepts_dashscope_intl() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    for pid in DASHSCOPE_PROVIDERS:
        assert pid not in res.rejected_providers
        assert pid in res.fleet["backends"]
    assert next(m for m in res.fleet["models"] if m["id"] == "qwen4-max")["backend"] == "dashscope-intl"
    assert next(m for m in res.fleet["models"] if m["id"] == "kimi-k3.1-pro")["backend"] == "neuralwatt"
