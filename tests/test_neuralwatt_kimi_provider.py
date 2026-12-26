"""Targeted tests for canonical kimi-k3.1-pro primary NeuralWatt routing and DashScope SG failover."""
from __future__ import annotations

import importlib.util
import json
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from adapters import ADAPTER_KINDS
from core import model_blocks_ssot
from core.fleet_compiler import compile_from_disk
from core.http_post_routing import prepare_route_request
from core.passthrough_effort_map import apply_attempt_effort_map
from core.provider_manifest import load_manifests, providers_dir
from core.routing_contract import ROUTING_ALGORITHM, RouteSpec
from core.transport_routing import RouteDraw, route_order

ROOT = Path(__file__).resolve().parents[1]
DASHSCOPE_FAILOVER = (
    "dashscope-intl",
    "dashscope-intl-k2",
    "dashscope-intl-k3",
    "dashscope-intl-k4",
)


def _load_fleet() -> dict:
    return json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))


def test_neuralwatt_manifest_declares_canonical_kimi_k31() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    assert dict(loaded.rejected_providers) == {}
    by_id = {m.provider_id: m for m in loaded.manifests}
    nw = by_id["neuralwatt"]
    assert nw.enabled is False
    assert nw.priority == 5
    assert nw.routing.weight == 0
    assert "kimi-k3.1-pro" in nw.discovery.static
    assert "kimi-k3.1-pro-flex" not in nw.discovery.static
    assert nw.family_rule.exact_map["kimi-k3.1-pro"] == "Moonshot"
    rule = nw.rule_for("kimi-k3.1-pro")
    assert rule is not None
    assert list(rule.fields["efforts"]) == ["off", "low", "medium", "high", "xhigh", "max"]
    assert rule.fields["default_effort"] == "high"
    assert rule.fields["context_window"] == 1048560
    assert rule.fields["max_tokens"] == 131072


def test_compiled_kimi_primary_neuralwatt_100pct_and_failover_chain() -> None:
    fleet = _load_fleet()
    models_by_id = {m["id"]: m for m in fleet["models"]}
    kimi = models_by_id["kimi-k3.1-pro"]
    assert kimi["backend"] == "dashscope-intl"
    assert kimi["efforts"] == ["off", "low", "medium", "high", "xhigh"]
    assert kimi["default_effort"] == "high"
    assert kimi["context_window"] == 1000000
    assert kimi["max_tokens"] == 65536
    assert "weight_sources" not in kimi["routing"]

    routes = {r["backend"]: (r["weight"], r["priority"]) for r in kimi["routing"]["routes"]}
    assert routes == {
        "dashscope-intl": (0, 10),
        "dashscope-intl-k2": (0, 11),
        "dashscope-intl-k3": (0, 12),
        "dashscope-intl-k4": (0, 13),
    }
    assert "neuralwatt" not in routes
    assert "neuralwatt-flex" not in routes

    expected = list(DASHSCOPE_FAILOVER)
    for i in range(100):
        assert list(route_order("kimi-k3.1-pro", kimi, f"seed-{i}")) == expected

    for eff in ("off", "low", "medium", "high", "xhigh"):
        assert fleet["aliases"][f"kimi-k3.1-pro-{eff}"] == {
            "backend_id": "kimi-k3.1-pro", "backend": "dashscope-intl", "effort": eff,
        }
    assert "kimi-k3.1-pro-max" not in fleet["aliases"]

    # qwen4-max stays 100% on dashscope-intl primary
    qwen = models_by_id["qwen4-max"]
    for i in range(25):
        assert list(route_order("qwen4-max", qwen, f"seed-{i}")) == list(DASHSCOPE_FAILOVER)


def test_kimi_failover_when_neuralwatt_unavailable() -> None:
    eligible_without_nw = [
        RouteSpec(route_id="dashscope-intl", backend="dashscope-intl", weight=0, priority=10),
        RouteSpec(route_id="dashscope-intl-k2", backend="dashscope-intl-k2", weight=0, priority=11),
        RouteSpec(route_id="dashscope-intl-k3", backend="dashscope-intl-k3", weight=0, priority=12),
        RouteSpec(route_id="dashscope-intl-k4", backend="dashscope-intl-k4", weight=0, priority=13),
    ]
    fleet = _load_fleet()
    kimi = next(m for m in fleet["models"] if m["id"] == "kimi-k3.1-pro")
    for i in range(25):
        order = list(
            route_order(
                "kimi-k3.1-pro",
                kimi,
                f"failover-seed-{i}",
                eligible=eligible_without_nw,
            )
        )
        assert order == list(DASHSCOPE_FAILOVER)


def test_multi_transport_weighted_random_and_fallback_behavior() -> None:
    specs = [
        RouteSpec(route_id="t-a", backend="transport-a", weight=50, priority=5),
        RouteSpec(route_id="t-b", backend="transport-b", weight=50, priority=5),
        RouteSpec(route_id="t-reserve", backend="transport-reserve", weight=0, priority=10),
    ]
    first_picks: Counter[str] = Counter()
    for i in range(120):
        draw = list(RouteDraw(specs, f"multi-seed-{i}".encode("utf-8")))
        assert len(draw) == 3
        assert draw[-1] == "transport-reserve"
        assert set(draw[:2]) == {"transport-a", "transport-b"}
        first_picks[draw[0]] += 1
    assert first_picks["transport-a"] > 0
    assert first_picks["transport-b"] > 0


def _kimi_base_request() -> dict:
    return {
        "model": "kimi-k3.1-pro",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 131072,
        "temperature": 0.0,
        "top_p": 0.9,
        "thinking": {"type": "disabled"},
    }


def test_kimi_prepare_route_request_neuralwatt_effort_map() -> None:
    nw_manifest = load_manifests(providers_dir(), ADAPTER_KINDS).manifests
    nw = next(m for m in nw_manifest if m.provider_id == "neuralwatt")
    rule = nw.rule_for("kimi-k3.1-pro")
    assert rule is not None
    nw_selected = {
        "id": "kimi-k3.1-pro",
        "backend": "neuralwatt",
        "efforts": list(rule.fields["efforts"]),
        "default_effort": rule.fields["default_effort"],
        "context_window": rule.fields["context_window"],
        "max_tokens": rule.fields["max_tokens"],
        "input": list(rule.fields["input"]),
    }

    prepared_nw = prepare_route_request(
        _kimi_base_request(),
        nw_selected,
        "kimi-k3.1-pro",
        alias_effort="off",
        effort_on=True,
    )
    assert prepared_nw["reasoning_effort"] == "off"
    assert prepared_nw["temperature"] == 0.0
    assert prepared_nw["top_p"] == 0.9
    assert prepared_nw["max_tokens"] == 131072

    nw_params = nw.params
    adapter = SimpleNamespace(
        id="neuralwatt",
        config={"params": {"effort_field": nw_params.effort_field, "effort_map": nw_params.effort_map}},
    )
    mapped_obj, mapped_body = apply_attempt_effort_map(
        SimpleNamespace(request=prepared_nw, model=nw_selected),
        adapter,
        json.dumps(prepared_nw).encode("utf-8"),
    )
    assert mapped_obj.request["reasoning_effort"] == "none"
    assert "thinking" not in mapped_obj.request
    assert json.loads(mapped_body)["reasoning_effort"] == "none"


def test_kimi_prepare_route_request_dashscope_clamp() -> None:
    fleet = _load_fleet()
    kimi = next(m for m in fleet["models"] if m["id"] == "kimi-k3.1-pro")
    sg_route = next(r for r in kimi["routing"]["routes"] if r["backend"] == "dashscope-intl")
    sg_selected = {**kimi, **sg_route, "backend": "dashscope-intl"}
    prepared_sg = prepare_route_request(
        _kimi_base_request(),
        sg_selected,
        "kimi-k3.1-pro",
        alias_effort="off",
        effort_on=True,
    )
    assert prepared_sg["reasoning_effort"] == "off"
    assert prepared_sg["max_tokens"] == 65536


def test_model_blocks_ssot_includes_neuralwatt_for_kimi() -> None:
    transports = model_blocks_ssot.cli_transports("kimi-k3.1-pro")
    assert transports == ("opencode", "neuralwatt", "dashscope-intl")
    skills_ssot = os.environ.get("BRIDGE_MODEL_BLOCKS_SSOT_PATH")
    if skills_ssot and Path(skills_ssot).is_file():
        spec = importlib.util.spec_from_file_location("skills_model_blocks_ssot", skills_ssot)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.cli_transports("kimi-k3.1-pro") == transports


def test_compile_from_disk_neuralwatt_kimi_k31_primary() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    assert res.fleet["backends"]["neuralwatt"]["enabled"] is False
    kimi = next(m for m in res.fleet["models"] if m["id"] == "kimi-k3.1-pro")
    assert kimi["backend"] == "dashscope-intl"
    assert kimi["routing"]["algorithm"] == ROUTING_ALGORITHM


def test_cli_transports_handles_variant_effort_suffixes() -> None:
    cases = [
        ("glm-5.3-flex-high", ("opencode", "neuralwatt-flex")),
        ("glm-5.3-flash-medium", ("neuralwatt", "opencode")),
        ("mimo-v2.6-pro-flex-low", ("opencode", "neuralwatt-flex")),
        ("mimo-v2.6-pro-flex-max", ("opencode", "neuralwatt-flex")),
        ("deepseek-v4.1-flash-speed-high", ("neuralwatt-speed", "neuralwatt", "opencode-go")),
        ("kimi-k3.1-pro-flex-medium", ("opencode", "neuralwatt-flex")),
        ("kimi-k3.1-pro-flex-high", ("opencode", "neuralwatt-flex")),
        ("deepseek-v4.1-flash-flex-high", ("neuralwatt-flex",)),
        ("unknown-model-flex", ("opencode", "neuralwatt-flex")),
        ("claude-custom-flex-high", ("opencode", "neuralwatt-flex")),
    ]
    for model_id, expected in cases:
        assert model_blocks_ssot.cli_transports(model_id) == expected
    lint_md = (
        "## 1. Активные ограничения\n"
        "| Модель / транспорт | Статус | Причина | Обновлено | Снятие |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| `glm-5.3-flex-high` / `neuralwatt-flex` | LIMIT-BLOCKED | test | 2026-12-04 | до ручной чистки |\n"
        "| `mimo-v2.6-pro-flex-low` / `opencode` | LIMIT-BLOCKED | test | 2026-12-04 | до ручной чистки |\n"
    )
    assert model_blocks_ssot.lint_model_notes(lint_md) == ()
