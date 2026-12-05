"""Targeted tests for Cloud.ru Evolution FM (GigaChat 4 708B A41B) transport & normalization."""
from __future__ import annotations

import json
from pathlib import Path

from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import StreamOutcome, relay_sse
from core.fleet_compiler import compile_from_disk
from core.nonstream_aggregator import aggregate_events, normalize_completion_payload
from core.passthrough_autonomy import PassthroughOptions, prepare_passthrough_request
from core.provider_manifest import load_manifests, providers_dir
from core.turn_outcome_policy import meta_pair_is_fatal
from core.zero_canon_http import filter_zero_canon_providers

ROOT = Path(__file__).resolve().parents[1]
CLOUDRU_URL = "http://127.0.0.1:10830/cloudru/v1"


def test_cloudru_manifest_valid_and_compiled() -> None:
    loaded = load_manifests(providers_dir(), ADAPTER_KINDS)
    assert dict(loaded.rejected_providers) == {}
    by_id = {m.provider_id: m for m in loaded.manifests}
    assert "cloudru" in by_id
    m = by_id["cloudru"]
    assert m.kind == "passthrough"
    assert m.enabled is True
    assert m.owned_by == "cloudru"
    assert m.priority == 10
    assert m.routing.weight == 0
    assert m.limits.max_concurrent == 10
    assert m.limits.quota_group == "cloudru"
    assert m.limits.timeout_s == 300
    assert m.params.effort_field == "reasoning_effort"
    assert m.params.input_includes_cache is False

    compiled = compile_from_disk(kinds=ADAPTER_KINDS)
    assert "cloudru" not in compiled.rejected_providers
    assert "cloudru" in compiled.fleet["backends"]
    backend = compiled.fleet["backends"]["cloudru"]
    assert backend["base_url"] == CLOUDRU_URL
    assert backend["max_concurrent"] == 10
    assert backend["params"]["input_includes_cache"] is False
    model = next(x for x in compiled.fleet["models"] if x["id"] == "gigachat-4-708b-a41")
    assert model["backend"] == "gigachat-corp"
    cloudru_route = next(r for r in model["routing"]["routes"] if r["backend"] == "cloudru")
    assert cloudru_route["weight"] == 0
    assert cloudru_route["upstream_model"] == "GigaChat/GigaChat-4-708B-A41"
    cloudru_model = {**model, **cloudru_route}
    assert model["efforts"] == ["off", "low", "medium", "high"]
    assert model["default_effort"] == "high"
    assert model["context_window"] == 524288
    assert model["max_tokens"] == 65536
    assert compiled.fleet["aliases"]["gigachat-4-708b-a41-high"] == {
        "backend_id": "gigachat-4-708b-a41",
        "backend": "gigachat-corp",
        "effort": "high",
    }
    assert compiled.fleet["aliases"]["gigachat-4-708b-a41-off"] == {
        "backend_id": "gigachat-4-708b-a41",
        "backend": "gigachat-corp",
        "effort": "off",
    }

    prepared, _eff = prepare_passthrough_request(
        {"model": "gigachat-4-708b-a41", "reasoning_effort": "high", "messages": []},
        cloudru_model,
        "gigachat-4-708b-a41",
        PassthroughOptions(effort_on=True),
    )
    assert prepared["model"] == "GigaChat/GigaChat-4-708B-A41"
    assert prepared["reasoning_effort"] == "high"
    alias_prepared, alias_eff = prepare_passthrough_request(
        {"model": "gigachat-4-708b-a41-high", "messages": []},
        cloudru_model,
        "gigachat-4-708b-a41",
        PassthroughOptions(alias=("gigachat-4-708b-a41-high", "gigachat-4-708b-a41"), alias_effort="high", effort_on=True),
    )
    assert alias_prepared["model"] == "GigaChat/GigaChat-4-708B-A41"
    assert alias_prepared["reasoning_effort"] == "high"
    assert alias_eff.value == "high"


def test_zero_canon_allows_cloudru_georouter_and_blocks_traversal() -> None:
    kept = filter_zero_canon_providers(
        [
            {"backend": "cloudru", "base_url": CLOUDRU_URL},
            {"backend": "cloudru-bypass", "base_url": "http://127.0.0.1:10830/cloudru/../sg-openai/v1"},
            {"backend": "cloudru-query", "base_url": f"{CLOUDRU_URL}?x=1"},
        ],
        "Zero-Canon",
        codex_v2_enabled=True,
    )
    assert [p["backend"] for p in kept] == ["cloudru"]


def test_cloudru_usage_normalization_adds_cached_tokens() -> None:
    raw = json.dumps(
        {
            "id": "chatcmpl-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        }
    ).encode("utf-8")
    out = json.loads(normalize_completion_payload(raw, input_includes_cache=False).decode("utf-8"))
    assert out["usage"]["prompt_tokens"] == 520
    assert out["usage"]["completion_tokens"] == 30
    assert out["usage"]["total_tokens"] == 550
    assert out["usage"]["prompt_tokens_details"]["cached_tokens"] == 400


def test_response_filter_fails_closed_everywhere() -> None:
    import pytest
    from core.nonstream_aggregator import NonstreamError

    assert meta_pair_is_fatal("finish_reason", "response_filter") is True

    raw = json.dumps(
        {
            "id": "chatcmpl-rf",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": ""}, "finish_reason": "response_filter"}],
        }
    ).encode("utf-8")
    with pytest.raises(NonstreamError) as exc_info:
        normalize_completion_payload(raw, input_includes_cache=False)
    assert exc_info.value.code == "upstream_response_filter"

    sse_lines = [
        b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n',
        b"\n",
        b'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"response_filter"}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    with pytest.raises(NonstreamError) as sse_exc:
        aggregate_events(((line, line.decode()[5:].strip() if line.startswith(b"data:") else None) for line in sse_lines), None, 65536, input_includes_cache=False)
    assert sse_exc.value.code == "upstream_response_filter"

    from adapters.passthrough_adapter import PassthroughLimits

    idx = {"i": 0}
    written: list[bytes] = []

    def readline(_n: int) -> bytes:
        pos = idx["i"]
        idx["i"] += 1
        return sse_lines[pos] if pos < len(sse_lines) else b""

    outcome: StreamOutcome = relay_sse(
        readline,
        written.append,
        tool_schemas=None,
        limits=PassthroughLimits(max_body_bytes=65536),
        sanitize=False,
        input_includes_cache=False,
    )
    assert outcome.error_emitted is True
    assert any(b"upstream_response_filter" in chunk for chunk in written)
