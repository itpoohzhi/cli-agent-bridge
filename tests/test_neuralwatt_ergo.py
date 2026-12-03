"""Targeted tests for the Amazon Ergo (NeuralWatt) model: fleet, catalog, manifest, server."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from adapters import ADAPTER_KINDS
from core.fleet_compiler import compile_from_disk
from core.provider_manifest import load_manifests, providers_dir
from core.routing_contract import parse_routes
from core.zero_canon_http import (
    filter_zero_canon_providers,
    should_forward_review_profile,
)

ROOT = Path(__file__).resolve().parents[1]


def _fleet_model(model_id: str) -> dict[str, Any]:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    return next(m for m in fleet["models"] if m["id"] == model_id)


def _lock_entry(model_id: str) -> dict[str, Any]:
    data = json.loads((ROOT / "catalog.lock.json").read_text(encoding="utf-8"))
    node = data
    for key in ("models", "entries", "catalog"):
        if isinstance(node, dict) and isinstance(node.get(key), (dict, list)):
            node = node[key]
            break
    if isinstance(node, dict):
        return node[model_id]
    return next(e for e in node if model_id in (e.get("id"), e.get("model_id")))


def test_ergo_fleet_entry_contract() -> None:
    ergo = _fleet_model("ergo")
    assert ergo["backend"] == "neuralwatt"
    assert ergo["name"] == "Amazon Ergo (NeuralWatt)"
    assert ergo["efforts"] == ["off", "high"]
    assert ergo["default_effort"] == "high"
    assert ergo["context_window"] == 1048560
    assert ergo["max_tokens"] == 131072
    assert ergo["images"] == {
        "cli_registry": "explicit_unsupported",
        "status": "unsupported",
    }


def test_ergo_catalog_lock_entry_is_quarantined_neuralwatt() -> None:
    entry = _lock_entry("ergo")
    assert entry["provider"] == "neuralwatt"
    assert entry["family"] == "Amazon"
    assert entry["family_source"] == "exact_map"
    assert entry["in_fleet"] is True
    assert entry["status"] == "quarantine"
    assert entry["quorum_eligible"] is False
    assert entry["quota_group"] == "neuralwatt"
    assert entry["efforts_proven"] == []
    assert entry["alternates"] == []
    assert entry["history"] == []


def test_ergo_manifest_override_and_family_rule() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    by_id = {m.provider_id: m for m in loaded.manifests}
    m = by_id["neuralwatt"]
    rule = m.rule_for("ergo")
    assert rule is not None
    assert rule.model_id == "ergo"
    assert rule.fields["efforts"] == ["off", "high"]
    assert rule.fields["max_tokens"] == 131072
    assert m.family_rule.exact_map["ergo"] == "Amazon"


def test_compile_from_disk_keeps_ergo_on_neuralwatt() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    assert "neuralwatt" not in res.rejected_providers
    entry = next(m for m in res.fleet["models"] if m["id"] == "ergo")
    assert entry["backend"] == "neuralwatt"
    assert entry["efforts"] == ["off", "high"]


def test_ergo_public_card_and_effort_resolution() -> None:
    import server

    card = next(c for c in server._build_models_list() if c["id"] == "ergo")
    assert card["max_output_tokens"] == 131072
    fields = server.resolve_model_effort_fields("ergo", server._effort_specs())
    assert fields is not None
    assert tuple(fields.supported_efforts) == ("off", "high")
    assert server._resolve_model_alias("ergo-high", server.FLEET["models"]) == (
        "ergo",
        "high",
    )


def _run_dialect(req: dict[str, Any]) -> dict[str, Any]:
    from core import manifest_dialect_dispatch as mdd

    params = {
        "effort_field": "reasoning_effort",
        "effort_map": {"off": {"reasoning_effort": "none"}},
        "adaptive_whitelist": ["reasoning_effort", "temperature", "top_p"],
        "strip_always": ["thinking"],
    }
    adapter = SimpleNamespace(adapter_id="neuralwatt", config={"params": params})
    ctx = SimpleNamespace(
        model={"backend": "neuralwatt"},
        model_id="ergo",
        request=req,
        alias_effort=None,
        handler=SimpleNamespace(headers={}),
    )
    return mdd._apply_manifest_dialect(
        dict(req), ctx, SimpleNamespace(request=req), adapter, params
    )


def test_ergo_manifest_dialect_keeps_model_and_high_effort() -> None:
    req = {"model": "ergo", "reasoning_effort": "high", "temperature": 0.6}
    out = _run_dialect(req)
    assert out["model"] == "ergo"
    assert out.get("reasoning_effort") == "high"

    off_req = {
        "model": "ergo",
        "reasoning_effort": "off",
        "temperature": 0.0,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
    }
    off_out = _run_dialect(off_req)
    assert off_out["model"] == "ergo"
    assert off_out.get("reasoning_effort") == "none"
    assert off_out.get("temperature") == 0.0
    assert "thinking" not in off_out


def test_ergo_zero_canon_isolation_and_provider_allowlist() -> None:
    assert should_forward_review_profile("http://127.0.0.1:10830/neuralwatt/v1", "") is False

    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    provider_configs = {
        bid: fleet["backends"][bid]
        for bid in ("neuralwatt-speed", "neuralwatt", "opencode-go")
    }
    ergo = _fleet_model("ergo")
    # Single-backend model: no multi-route `routing.routes` section.
    assert parse_routes(ergo) == ()

    allowed = filter_zero_canon_providers(
        [ergo["backend"]], model_id="ergo", provider_configs=provider_configs
    )
    assert allowed == ["neuralwatt"]

    denied_filtered = filter_zero_canon_providers(
        ["openai-key-2", ergo["backend"]],
        model_id="ergo",
        provider_configs=provider_configs,
    )
    assert denied_filtered == ["neuralwatt"]


def test_ergo_usage_telemetry_json_and_sse_bytes() -> None:
    from core.telemetry_usage import extract_usage

    body = json.dumps(
        {
            "id": "chatcmpl-ergo-1",
            "model": "ergo",
            "usage": {
                "prompt_tokens": 2048,
                "completion_tokens": 512,
                "total_tokens": 2560,
                "prompt_tokens_details": {"cached_tokens": 1024},
                "completion_tokens_details": {"reasoning_tokens": 384},
            },
        }
    ).encode("utf-8")
    u_json = extract_usage(body)
    assert u_json is not None
    assert u_json["input_tokens"] == 2048
    assert u_json["output_tokens"] == 512
    assert u_json["cache_read_tokens"] == 1024
    assert u_json["reasoning_tokens"] == 384

    sse = (
        'data: {"id":"chatcmpl-ergo-2","choices":[{"delta":{"content":"ok"}}]}\n\n'
        'data: {"id":"chatcmpl-ergo-2","choices":[],"usage":{"prompt_tokens":3000,'
        '"completion_tokens":600,"total_tokens":3600,'
        '"prompt_tokens_details":{"cached_tokens":2500},'
        '"completion_tokens_details":{"reasoning_tokens":450}}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    u_sse = extract_usage(sse)
    assert u_sse is not None
    assert u_sse["input_tokens"] == 3000
    assert u_sse["output_tokens"] == 600
    assert u_sse["cache_read_tokens"] == 2500
    assert u_sse["reasoning_tokens"] == 450
