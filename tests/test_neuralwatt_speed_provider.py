"""Targeted tests for neuralwatt-speed provider, Standard/OpenCode-Go backfill, telemetry, and Zero-Canon isolation."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from adapters import ADAPTER_KINDS
from core.fleet_compiler import compile_from_disk
from core.http_post_routing import prepare_route_request
from core.param_adapter import strip_zero_temperature_for_reasoning
from core.passthrough_facade import _selected
from core.provider_manifest import load_manifests, providers_dir
from core.routing_contract import parse_routes
from core.transport_routing import route_order
from core.zero_canon_http import filter_zero_canon_providers, should_forward_review_profile

ROOT = Path(__file__).resolve().parents[1]


def test_neuralwatt_speed_manifest_loaded_and_quota_invariants() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    by_id = {m.provider_id: m for m in loaded.manifests}
    assert "neuralwatt-speed" in by_id
    m = by_id["neuralwatt-speed"]
    assert m.kind == "passthrough"
    assert m.enabled is True
    assert m.priority == 4
    assert m.routing.weight == 100
    assert m.owned_by == "neuralwatt-speed"
    assert m.limits.max_concurrent == 20
    assert m.limits.quota_group == "neuralwatt-speed"
    assert m.limits.timeout_s == 900
    assert {402, 403, 429, 503}.issubset(set(m.failover.statuses))
    assert m.failover.pool == "neuralwatt-speed"
    assert m.failover.pool_label == "NeuralWatt Speed"

    nw = by_id["neuralwatt"].limits.max_concurrent
    nw_speed = m.limits.max_concurrent
    nw_flex = by_id["neuralwatt-flex"].limits.max_concurrent
    assert (nw, nw_speed, nw_flex) == (20, 20, 20)
    # Each pool has its own configurable concurrency allocation.


def test_neuralwatt_speed_compiled_routes_and_standard_backfill() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert "neuralwatt-speed" in fleet["backends"]
    backend = fleet["backends"]["neuralwatt-speed"]
    assert backend["base_url"] == "http://127.0.0.1:10830/neuralwatt/v1"
    assert backend["api_key_env"] == "NEURALWATT_API_KEY"
    assert backend["max_concurrent"] == 20

    models_by_id = {m["id"]: m for m in fleet["models"]}
    ds_speed = models_by_id["deepseek-v4.1-flash-speed"]
    assert ds_speed["backend"] == "neuralwatt-speed"
    assert ds_speed["efforts"] == ["off", "low", "high", "xhigh", "max"]
    assert ds_speed["default_effort"] == "xhigh"
    assert ds_speed["context_window"] == 1048560
    assert ds_speed["max_tokens"] == 393216

    routes = {r["backend"]: r for r in ds_speed["routing"]["routes"]}
    assert set(routes) == {"neuralwatt-speed", "neuralwatt", "opencode-go"}
    assert (routes["neuralwatt-speed"]["weight"], routes["neuralwatt-speed"]["priority"]) == (100, 4)
    assert (routes["neuralwatt"]["weight"], routes["neuralwatt"]["priority"]) == (0, 5)
    assert routes["neuralwatt"]["upstream_model"] == "deepseek-v4.1-flash"
    assert (routes["opencode-go"]["weight"], routes["opencode-go"]["priority"]) == (0, 10)
    assert routes["opencode-go"]["upstream_model"] == "deepseek-v4.1-flash"

    for i in range(50):
        order = list(route_order("deepseek-v4.1-flash-speed", ds_speed, f"seed-{i}"))
        assert order == ["neuralwatt-speed", "neuralwatt", "opencode-go"]

    # Non-speed Standard deepseek-v4.1-flash is owned by opencode-go; speed model above is untouched.
    ds_std = models_by_id["deepseek-v4.1-flash"]
    assert ds_std["backend"] == "opencode-go"
    assert {r["backend"]: r["weight"] for r in ds_std["routing"]["routes"]} == {
        "neuralwatt": 0,
        "opencode-go": 100,
    }
    for suffix, effort in (
        ("off", "off"),
        ("low", "low"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
    ):
        alias = fleet["aliases"][f"deepseek-v4.1-flash-speed-{suffix}"]
        assert alias == {"backend_id": "deepseek-v4.1-flash-speed", "backend": "neuralwatt-speed", "effort": effort}


def test_backfill_route_rewrites_upstream_model_to_standard() -> None:
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    ds_speed = next(m for m in fleet["models"] if m["id"] == "deepseek-v4.1-flash-speed")
    specs = {spec.backend: spec for spec in parse_routes(ds_speed)}
    fake_host = SimpleNamespace(BACKENDS={"neuralwatt-speed": object(), "neuralwatt": object(), "opencode-go": object()})

    @dataclass_stub
    class _Route:
        model: dict
        host: object

    base_route = _Route(model=ds_speed, host=fake_host)

    # Primary speed route sends deepseek-v4.1-flash-speed
    sel_speed, _ = _selected(base_route, specs["neuralwatt-speed"])
    prep_speed = prepare_route_request(
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "xhigh", "messages": [{"role": "user", "content": "hi"}]},
        sel_speed.model,
        "deepseek-v4.1-flash-speed",
    )
    assert prep_speed["model"] == "deepseek-v4.1-flash-speed"

    # Standard backfill route rewrites upstream model to deepseek-v4.1-flash (non-speed)
    sel_std, _ = _selected(base_route, specs["neuralwatt"])
    prep_std = prepare_route_request(
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "xhigh", "messages": [{"role": "user", "content": "hi"}]},
        sel_std.model,
        "deepseek-v4.1-flash-speed",
    )
    assert prep_std["model"] == "deepseek-v4.1-flash"

    # OpenCode Go backfill also rewrites upstream model to deepseek-v4.1-flash, accepts xhigh, and clamps max_tokens
    sel_go, _ = _selected(base_route, specs["opencode-go"])
    assert "xhigh" in sel_go.model["efforts"]
    assert sel_go.model["default_effort"] == "xhigh"
    prep_go = prepare_route_request(
        {
            "model": "deepseek-v4.1-flash-speed",
            "reasoning_effort": "xhigh",
            "max_tokens": 393216,
            "messages": [{"role": "user", "content": "hi"}],
        },
        sel_go.model,
        "deepseek-v4.1-flash-speed",
    )
    assert prep_go["model"] == "deepseek-v4.1-flash"
    assert prep_go["max_tokens"] == 384000

    # OpenCode Go backfill off contract uses thinking: {type: disabled}
    from core.passthrough_effort_map import apply_prepared_off_patch

    off_go = apply_prepared_off_patch(
        prep_go,
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "off"},
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "off"},
        SimpleNamespace(id="opencode-go", config={}),
        "opencode-go",
    )
    assert off_go.get("thinking") == {"type": "disabled"}
    assert "reasoning_effort" not in off_go


def test_parse_route_rejects_empty_or_none_upstream_model() -> None:
    import pytest
    from core.catalog_routes import parse_route

    for bad in (None, "", "   ", 123):
        with pytest.raises(ValueError, match="routing_identifier_invalid"):
            parse_route({"route_id": "nw", "backend": "nw", "weight": 0, "priority": 5, "upstream_model": bad})


def dataclass_stub(cls):
    from dataclasses import dataclass

    return dataclass(cls)


def test_neuralwatt_speed_strips_zero_temp_and_enforces_zero_canon_isolation() -> None:
    stripped = strip_zero_temperature_for_reasoning(
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "xhigh", "temperature": 0.0},
        "deepseek-v4.1-flash-speed",
        logical_effort="xhigh",
        backend_id="neuralwatt-speed",
    )
    assert "temperature" not in stripped

    kept_off = strip_zero_temperature_for_reasoning(
        {"model": "deepseek-v4.1-flash-speed", "reasoning_effort": "none", "temperature": 0.0},
        "deepseek-v4.1-flash-speed",
        logical_effort="off",
        backend_id="neuralwatt-speed",
    )
    assert kept_off["temperature"] == 0.0

    # Zero-Canon header isolation: external loopback georouter never receives X-Review-Profile
    assert should_forward_review_profile("http://127.0.0.1:10830/neuralwatt/v1", "") is False

    # Zero-Canon provider allowlist admits neuralwatt-speed + neuralwatt + opencode-go on :10830
    fleet = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    ds_speed = next(m for m in fleet["models"] if m["id"] == "deepseek-v4.1-flash-speed")
    specs = parse_routes(ds_speed)
    provider_configs = {
        bid: fleet["backends"][bid]
        for bid in ("neuralwatt-speed", "neuralwatt", "opencode-go")
    }
    allowed = filter_zero_canon_providers(
        specs,
        model_id="deepseek-v4.1-flash-speed",
        provider_configs=provider_configs,
    )
    assert [s.backend for s in allowed] == ["neuralwatt", "neuralwatt-speed", "opencode-go"]


def test_compile_from_disk_accepts_neuralwatt_speed_and_usage_telemetry() -> None:
    res = compile_from_disk(kinds=ADAPTER_KINDS)
    assert "neuralwatt-speed" not in res.rejected_providers
    assert "neuralwatt-speed" in res.fleet["backends"]
    assert any(m["id"] == "deepseek-v4.1-flash-speed" for m in res.fleet["models"])

    # Verify telemetry token extraction for both stream=false JSON and SSE stream=true with include_usage=true
    from core.telemetry_usage import extract_usage

    nonstream_body = json.dumps(
        {
            "id": "chatcmpl-nw-speed-1",
            "model": "deepseek-v4.1-flash-speed",
            "usage": {
                "prompt_tokens": 2048,
                "completion_tokens": 512,
                "total_tokens": 2560,
                "prompt_tokens_details": {"cached_tokens": 1024},
                "completion_tokens_details": {"reasoning_tokens": 384},
            },
        }
    ).encode("utf-8")
    u_json = extract_usage(nonstream_body)
    assert u_json is not None
    assert u_json["input_tokens"] == 2048
    assert u_json["output_tokens"] == 512
    assert u_json["cache_read_tokens"] == 1024
    assert u_json["reasoning_tokens"] == 384

    sse_body = (
        'data: {"id":"chatcmpl-nw-speed-2","choices":[{"delta":{"content":"ok"}}]}\n\n'
        'data: {"id":"chatcmpl-nw-speed-2","choices":[],"usage":{"prompt_tokens":3000,"completion_tokens":600,'
        '"total_tokens":3600,"prompt_tokens_details":{"cached_tokens":2500},'
        '"completion_tokens_details":{"reasoning_tokens":450}}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    u_sse = extract_usage(sse_body)
    assert u_sse is not None
    assert u_sse["input_tokens"] == 3000
    assert u_sse["output_tokens"] == 600
    assert u_sse["cache_read_tokens"] == 2500
    assert u_sse["reasoning_tokens"] == 450


def test_neuralwatt_speed_session_affinity_header_and_failover_compiled() -> None:
    from core.fleet_compiler import backend_entry

    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    manifest = next(m for m in loaded.manifests if m.provider_id == "neuralwatt-speed")
    entry = backend_entry(manifest)
    assert entry["per_request_headers"] == {"x-opencode-session": "{session_affinity}"}
    assert entry["failover_pool"] == "neuralwatt-speed"
    assert entry["failover_pool_label"] == "NeuralWatt Speed"
    assert {402, 403, 429, 503}.issubset(set(entry["failover_statuses"]))

    res = compile_from_disk(kinds=ADAPTER_KINDS)
    backend = res.fleet["backends"]["neuralwatt-speed"]
    assert backend["per_request_headers"] == {"x-opencode-session": "{session_affinity}"}
    assert backend["max_concurrent"] == 20


def test_opencode_go_manifest_concurrency_timeout_and_sibling_consistency() -> None:
    from core.fleet_compiler import backend_entry
    from core.provider_manifest import read_yaml_file, validate_manifest

    path = ROOT / "providers.d" / "opencode-go.yaml"
    result = validate_manifest(read_yaml_file(path), ADAPTER_KINDS, filename=path.name)
    assert result.errors == ()
    assert result.manifest is not None
    manifest = result.manifest
    assert manifest.limits.max_concurrent == 20
    assert manifest.limits.timeout_s == 600
    assert manifest.limits.quota_group == "opencode-go"
    assert manifest.failover.pool == "opencode-go"
    assert manifest.failover.pool_label == "OpenCode Go"
    base_entry = backend_entry(manifest)
    assert base_entry["max_concurrent"] == 20
    assert base_entry["per_request_headers"] == {"x-opencode-session": "{session_affinity}"}

    for sibling in ("opencode-go-sub1", "opencode-go-sub2", "opencode-go-claude"):
        sib_path = ROOT / "providers.d" / f"{sibling}.yaml"
        sib = validate_manifest(read_yaml_file(sib_path), ADAPTER_KINDS, filename=sib_path.name)
        assert sib.errors == (), sibling
        assert sib.manifest is not None
        entry = backend_entry(sib.manifest)
        assert entry["base_url"] == base_entry["base_url"], sibling
        assert entry["per_request_headers"] == base_entry["per_request_headers"], sibling
        assert sib.manifest.limits.quota_group == sibling
