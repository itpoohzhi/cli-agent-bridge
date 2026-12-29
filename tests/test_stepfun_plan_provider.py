"""Контракты StepFun Plan без сети и чтения ключей."""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from adapters.passthrough_adapter import PassthroughAdapter
from core import model_blocks_ssot as blocks
from core import passthrough_effort_map as effort
from core import passthrough_exchange as exchange
from core.provider_manifest import validate_manifest
from core.route_attempts import failover_from_mapping, is_route_refusal_status
from core.subbridge_zero_canon import should_forward_review_profile
from core.zero_canon_http import filter_zero_canon_providers
from tests.unit._passthrough_tool_sink import _CollectSink, _MemorySocket

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "stepfun-plan"
PLAN_URL = "http://127.0.0.1:10830/step-plan/v1"
MODEL_LIMITS = {
    "step-5": (1024000, 128000),
    "step-5-preview": (1024000, 64000),
    "step-3.7-flash": (262144, 65536),
    "step-3.5-flash-2603": (262144, 65536),
    "step-3.5-flash": (262144, 65536),
}
USAGE = {
    "prompt_tokens": 4150,
    "completion_tokens": 80,
    "total_tokens": 4230,
    "reasoning_tokens": 17,
    "cached_tokens": 4096,
}


@pytest.fixture
def fleet() -> dict[str, Any]:
    result = json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
    assert isinstance(result, dict)
    return result


def _indexed_models(value: Any) -> dict[str, dict[str, Any]]:
    if isinstance(value, dict):
        assert all(isinstance(item, dict) for item in value.values())
        return value
    assert isinstance(value, list)
    result: dict[str, dict[str, Any]] = {}
    for item in value:
        assert isinstance(item, dict)
        identifier = item.get("id", item.get("name", item.get("model")))
        assert isinstance(identifier, str), item
        assert identifier not in result, identifier
        result[identifier] = item
    return result


def test_manifest() -> None:
    candidates = sorted((ROOT / "providers.d").glob(f"{PROVIDER}.y*ml"))
    assert len(candidates) == 1, candidates
    raw = candidates[0].read_text(encoding="utf-8")
    manifest = yaml.safe_load(raw)
    assert isinstance(manifest, dict)
    validate_manifest(manifest)
    assert manifest["provider_id"] == PROVIDER
    assert manifest["priority"] == 10
    assert manifest["routing"] == {"weight": 100}
    assert manifest["limits"] == {
        "max_concurrent": 10,
        "quota_group": PROVIDER,
        "timeout_s": 900,
    }
    bridge = manifest["transport"]["bridge"]
    assert bridge["base_url"] == PLAN_URL
    assert manifest["transport"]["direct"]["http"]["api_key_ref"] == {
        "fallback_file": "~/.config/opencode/stepfun-plan.key",
    }
    assert "efforts: ['off'," in raw
    models = _indexed_models(manifest["models_overrides"])
    assert set(models) == set(MODEL_LIMITS)
    for name, (context_window, max_tokens) in MODEL_LIMITS.items():
        model = models[name]
        assert model["context_window"] == context_window
        assert model["max_tokens"] == max_tokens
        if name == "step-5":
            assert model["efforts"] == ["low", "medium", "high", "xhigh", "max"]
            assert "off" not in model["efforts"]
            assert "none" not in model["efforts"]
        else:
            assert "off" in model["efforts"]
            assert "none" not in model["efforts"]


def test_fleet_models_and_routes(fleet: dict[str, Any]) -> None:
    assert isinstance(fleet["models"], list)
    models = _indexed_models(fleet["models"])
    for name in MODEL_LIMITS:
        assert models[name]["backend"] == PROVIDER
    routes = models["step-5"]["routing"]["routes"]
    assert isinstance(routes, list)
    assert len(routes) == 2
    assert {
        route["backend"]: (route["weight"], route["priority"])
        for route in routes
    } == {
        PROVIDER: (100, 10),
        "opencode-go-step": (0, 25),
    }
    for level in ("low", "medium", "high", "xhigh", "max"):
        assert fleet["aliases"][f"step-5-{level}"]["backend"] == PROVIDER
    assert "step-5-off" not in fleet["aliases"]


def _public_config(fleet: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in fleet["backends"][PROVIDER].items()
        if key not in {"api_key_ref", "headers_from_json"}
    }


def test_off_patch(fleet: dict[str, Any]) -> None:
    adapter = PassthroughAdapter(PROVIDER, _public_config(fleet), lambda: {})
    try:
        assert effort.resolve_provider_off_patch(adapter, PROVIDER) == {
            "reasoning_effort": "none",
        }
        prepared = {
            "model": "step-5",
            "reasoning_effort": "high",
            "thinking": {"type": "disabled"},
        }
        result = effort.apply_prepared_off_patch(
            prepared, {"reasoning_effort": "off"}, None, adapter, PROVIDER,
        )
        assert result == {"model": "step-5", "reasoning_effort": "none"}
        assert prepared == {
            "model": "step-5",
            "reasoning_effort": "high",
            "thinking": {"type": "disabled"},
        }
    finally:
        adapter.shutdown()


def _response_body(stream: bool) -> bytes:
    common = {"id": "step-plan-completion", "model": "step-5"}
    if not stream:
        return json.dumps({
            **common,
            "object": "chat.completion",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
            "usage": USAGE,
        }).encode()
    chunks = [
        {**common, "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": "ok"},
            "finish_reason": None,
        }]},
        {**common, "choices": [{
            "index": 0, "delta": {}, "finish_reason": "stop",
        }]},
        {**common, "choices": [], "usage": USAGE},
    ]
    return ("".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            + "data: [DONE]\n\n").encode()


def _adapter_call(
    adapter: PassthroughAdapter,
    stream: bool,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Mock, Mock]:
    response = http.client.HTTPResponse(_MemorySocket(_response_body(stream), stream))
    response.begin()
    response.headers["X-Request-Id"] = "step-plan-request"
    connection = Mock(spec=http.client.HTTPConnection)
    connection.sock = None
    connection.getresponse.return_value = response
    opened = Mock(return_value=connection)
    monkeypatch.setattr(adapter, "_open", opened)
    request: dict[str, Any] = {
        "model": "step-5", "stream": stream,
        "messages": [{"role": "user", "content": "hi"}],
    }
    if stream:
        request["stream_options"] = {"include_usage": True}
    sink = Mock(wraps=_CollectSink())
    try:
        adapter.handle(
            path="/v1/chat/completions", request=request,
            raw_body=json.dumps(request).encode(), headers=headers, sink=sink,
        )
    finally:
        response.close()
        connection.close()
    return sink, opened


def _text_fragments(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (bytes, bytearray, memoryview)):
        yield bytes(value).decode("utf-8")
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _text_fragments(key)
            yield from _text_fragments(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _text_fragments(item)


def _sink_text(sink: Mock) -> str:
    fragments: list[str] = []
    for call in sink.method_calls:
        fragments.extend(_text_fragments(call.args))
        fragments.extend(_text_fragments(call.kwargs))
    return "".join(fragments)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_usage_and_header_boundary(
    fleet: dict[str, Any], stream: bool, profile: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = PassthroughAdapter(PROVIDER, _public_config(fleet), lambda: {})
    headers = {
        "X-Request-Id": "step-plan-request",
        "X-Review-Profile": profile,
        "X-Subagent-Id": "coder-1",
    }
    try:
        with exchange.internal_trace_scope(headers.items()):
            wire = exchange._wire_headers(
                adapter, headers, 0, False, upstream_headers={},
            )
            sink, opened = _adapter_call(adapter, stream, headers, monkeypatch)
        opened.assert_called_once()
        text = _sink_text(sink)
        for key, value in USAGE.items():
            assert re.search(rf'"{key}"\s*:\s*{value}\b', text), text
        assert "x-request-id" in text.lower()
        assert "step-plan-request" in text
        if stream:
            assert "data: [DONE]" in text
        lowered = {key.lower(): value for key, value in wire.items()}
        assert "x-review-profile" not in lowered
        assert "x-subagent-id" not in lowered
        assert should_forward_review_profile("/step-plan/v1", "") is False
        assert filter_zero_canon_providers([PROVIDER], profile) == [PROVIDER]
    finally:
        adapter.shutdown()


def test_failover(fleet: dict[str, Any]) -> None:
    failover = failover_from_mapping(fleet["backends"][PROVIDER])
    assert failover.pool == PROVIDER
    assert failover.statuses == frozenset({401, 402, 403, 429, 503})
    for body in (
        b'{"error":{"type":"credit_exhausted"}}',
        b'{"error":{"type":"other_error","message":"INSUFFICIENT CREDIT"}}',
    ):
        for status in failover.statuses:
            assert is_route_refusal_status(
                status, body,
                extra_statuses=failover.statuses,
                extra_error_types=failover.error_types,
                message_markers=failover.message_markers,
            )
        for status in (200, 201, 400, 404):
            assert not is_route_refusal_status(
                status, body,
                extra_statuses=failover.statuses,
                extra_error_types=failover.error_types,
                message_markers=failover.message_markers,
            )


def test_model_blocks_ssot_transports_parity() -> None:
    for _, transports in blocks.MODEL_CLI_TRANSPORTS:
        for transport in transports:
            assert transport in blocks._KNOWN_TRANSPORTS

    assert blocks.normalize_transport("stepfun-plan") == "stepfun-plan"
    assert blocks.normalize_transport(":10830/step-plan/v1") == "stepfun-plan"
    assert blocks.normalize_transport("qoder-acp") == "qoder-acp"
    assert blocks.normalize_transport("qodercli") == "qoder-acp"
    assert blocks.normalize_transport("opencode-go-step") == "opencode-go"
