"""Контракты Quotio OpenCode Go без сети и чтения ключей."""

from __future__ import annotations

import http.client
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
import yaml

from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import PassthroughAdapter
from core import fleet_compiler as compiler
from core import passthrough_effort_map as effort
from core import passthrough_exchange as exchange
from core.compile_model_records import normalize_api_key_ref
from core.defaults import BRIDGE_TELEMETRY_BACKEND_TOPOLOGY, BRIDGE_TELEMETRY_TOPOLOGY
from core.provider_manifest import validate_manifest
from core.subbridge_zero_canon import should_forward_review_profile
from core.transport_credentials import resolve_credential
from core.zero_canon_http import filter_zero_canon_providers
from tests.unit._passthrough_tool_sink import _CollectSink, _MemorySocket

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "quotio-opencode-go"
BASE_URL = "http://127.0.0.1:8317/v1"
MODELS = ("minimax-m4", "step-5", "subq-savant-1.4-free")
QODER_SHARED_MODELS = ("minimax-m4", "step-5")
USAGE = {
    "prompt_tokens": 4150,
    "completion_tokens": 80,
    "total_tokens": 4230,
    "reasoning_tokens": 17,
    "cached_tokens": 4096,
}


def _manifest(provider: str) -> dict[str, Any]:
    return cast(dict[str, Any], yaml.safe_load(
        (ROOT / "providers.d" / f"{provider}.yaml").read_text(encoding="utf-8")
    ))


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return _manifest(PROVIDER)


@pytest.fixture(scope="module")
def fleet() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((ROOT / "fleet.json").read_text(encoding="utf-8")))


def _config(fleet: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fleet["backends"][PROVIDER].items()
            if k not in {"api_key_ref", "headers_from_json"}}


def test_manifest_contract(manifest: dict[str, Any]) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "providers.d/_schema/provider-manifest.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(manifest)
    result = validate_manifest(manifest, ADAPTER_KINDS, filename=f"{PROVIDER}.yaml")
    assert result.ok, result.errors
    assert manifest["manifest_version"] == 1
    assert manifest["provider_id"] == manifest["owned_by"] == PROVIDER
    assert manifest["kind"] == "passthrough"
    assert manifest["enabled"] is True and manifest["required"] is False
    assert manifest["priority"] == 22
    assert manifest["routing"] == {"weight": 50}
    assert manifest["limits"] == {"max_concurrent": 20, "quota_group": PROVIDER, "timeout_s": 600}
    assert manifest["discovery"] == {"method": "static", "static": list(MODELS)}
    assert manifest["family_rule"] == {
        "type": "exact_map",
        "exact_map": {"minimax-m4": "MiniMax", "step-5": "StepFun", "subq-savant-1.4-free": "SubQ"},
    }
    assert manifest["failover"] == {
        "statuses": [402, 403, 429, 503],
        "error_types": ["permission_error", "credit_exhausted", "payment_required", "rate_limit_error"],
        "message_markers": ["credit", "subscription", "usage limit", "go usage", "payment", "auth_unavailable"],
    }


def test_transport_contract(manifest: dict[str, Any]) -> None:
    assert manifest["transport"]["bridge"] == {"base_url": BASE_URL}
    assert manifest["transport"]["direct"] == {
        "type": "http",
        "http": {
            "base_url": BASE_URL,
            "path": "/chat/completions",
            "api_key_ref": {"fallback_file": "~/.config/quotio-client/api.key"},
            "per_request_headers": {"x-opencode-session": "{session_affinity}"},
            "stream": True,
            "response": {"field": "choices[0].message.content"},
        },
    }
    assert manifest["allow_base_url"] == [
        {"scheme": "http", "host": "127.0.0.1", "port": 8317, "path_prefix": "/v1"},
    ]
    assert manifest["params"] == {
        "effort_field": "reasoning_effort", "effort_map": {"off": {"reasoning_effort": "none"}},
        "adaptive_whitelist": ["reasoning_effort"], "strip_always": ["thinking"],
    }


@pytest.mark.parametrize(("model", "name", "efforts", "max_tokens", "context_window"), [
    ("minimax-m4", "MiniMax 4", ["low", "medium", "high", "xhigh", "max"], 262144, 1000000),
    ("step-5", "Step 5", ["off", "low", "medium", "high", "max"], 65536, 1000000),
    ("subq-savant-1.4-free", "SubQ Savant 1.4 Free",
     ["off", "low", "medium", "high", "xhigh", "max"], 262144, 4194304),
])
def test_model_contract(
    manifest: dict[str, Any], model: str, name: str, efforts: list[str],
    max_tokens: int, context_window: int,
) -> None:
    assert set(manifest["models_overrides"]) == set(MODELS)
    assert manifest["models_overrides"][model] == {
        "name": f"{name} (Quotio OpenCode Go)",
        "efforts": efforts,
        "default_effort": "high",
        "context_window": context_window,
        "max_tokens": max_tokens,
        "input": ["text"],
        "images": {"cli_registry": "explicit_supported", "status": "unverified", "method": None, "proof": None},
    }


def test_qoder_weights() -> None:
    qoder = _manifest("qoder-acp")
    assert qoder["routing"] == {"weight": 100}
    assert qoder["models_overrides"]["qwen4-max"]["route_weight"] == 0
    for model in QODER_SHARED_MODELS:
        assert qoder["models_overrides"][model]["route_weight"] == 50


@pytest.mark.parametrize("model_id", QODER_SHARED_MODELS)
def test_compiled_routes(fleet: dict[str, Any], manifest: dict[str, Any], model_id: str) -> None:
    model = next(m for m in fleet["models"] if m["id"] == model_id)
    assert model["backend"] == "qoder-acp"
    routes = model["routing"]["routes"]
    assert {r["backend"]: r["weight"] for r in routes if r["weight"] > 0} == {
        "qoder-acp": 50, PROVIDER: 50,
    }
    assert next(r for r in routes if r["backend"] == PROVIDER)["priority"] == 22
    backend = fleet["backends"][PROVIDER]
    assert backend["base_url"] == BASE_URL
    assert backend["max_concurrent"] == 20
    assert backend["params"] == manifest["params"]


def test_subq_compiled_route(fleet: dict[str, Any]) -> None:
    model = next(m for m in fleet["models"] if m["id"] == "subq-savant-1.4-free")
    assert model["backend"] == PROVIDER
    assert model["context_window"] == 4194304
    assert model["max_tokens"] == 262144
    assert model["efforts"] == ["off", "low", "medium", "high", "xhigh", "max"]
    assert model["default_effort"] == "high"
    if "owned_by" in model:
        assert model["owned_by"] == PROVIDER
    assert PROVIDER in fleet["backends"]
    # With a single backend, fleet_compile.py does not emit a `routing` key.
    if "routing" in model:
        routes = [r for r in model["routing"]["routes"] if r["backend"] == PROVIDER]
        assert len(routes) == 1
        route = routes[0]
        assert route["priority"] == 22
        assert route["weight"] == 50


def test_compiled_api_key_ref(fleet: dict[str, Any]) -> None:
    expected = "file:~/.config/quotio-client/api.key"
    assert fleet["backends"][PROVIDER]["api_key_ref"] == expected
    compiled = compiler.compile_fleet(ROOT / "providers.d")
    assert compiled["backends"][PROVIDER]["api_key_ref"] == expected


@pytest.mark.parametrize("ref", [
    {"file": "~/.config/example/api.key"},
    {"file": "file:~/.config/example/api.key"},
    {"fallback_file": "~/.config/example/api.key"},
    {"fallback_file": "file:~/.config/example/api.key"},
    {"file": "~/.config/example/api.key", "fallback_file": "~/.config/other/api.key"},
    {"file": "", "fallback_file": "~/.config/example/api.key"},
    {"file": None, "fallback_file": "~/.config/example/api.key"},
    "file:~/.config/example/api.key",
])
def test_compile_api_key_ref(manifest: dict[str, Any], ref: object) -> None:
    document = deepcopy(manifest)
    document["transport"]["direct"]["http"]["api_key_ref"] = ref
    result = validate_manifest(document, ADAPTER_KINDS, filename=f"{PROVIDER}.yaml")
    assert result.ok, result.errors
    assert result.manifest is not None
    header = compiler.load_header(ROOT / "providers.d" / "_fleet.yaml")
    header["default_model"] = MODELS[0]
    compiled = compiler.compile_catalog(header, [result.manifest], kinds=ADAPTER_KINDS)
    expected = "file:~/.config/example/api.key"
    assert compiled.fleet["backends"][PROVIDER]["api_key_ref"] == expected
    assert compiler._upstream_params(result.manifest)["api_key_ref"] == expected


@pytest.mark.parametrize("field", ["file", "fallback_file"])
@pytest.mark.parametrize("prefix", ["", "file:"])
def test_resolve_api_key_ref(tmp_path: Path, field: str, prefix: str) -> None:
    key_file = tmp_path / "api.key"
    key_file.write_text("test-quotio-key\n", encoding="utf-8")
    config = {"api_key_ref": normalize_api_key_ref({field: prefix + str(key_file)})}
    assert resolve_credential(config, env={}) == "test-quotio-key"
    key_file.write_text("rotated-test-key\n", encoding="utf-8")
    assert resolve_credential(config, env={}) == "rotated-test-key"
    key_file.unlink()
    assert resolve_credential(config, env={}) == ""


def test_telemetry_topology() -> None:
    assert BRIDGE_TELEMETRY_BACKEND_TOPOLOGY[PROVIDER] == (":8317", "direct (Quotio CLIProxyAPI)")
    nodes = BRIDGE_TELEMETRY_TOPOLOGY["tier2_l7_bridges"]["nodes"]
    matches = [node for node in nodes if PROVIDER in node.get("backends", [])]
    assert len(matches) == 1 and matches[0]["port"] == 8317


@pytest.mark.parametrize("model", ["step-5", "subq-savant-1.4-free"])
def test_step_off_patch(fleet: dict[str, Any], model: str) -> None:
    adapter = PassthroughAdapter(PROVIDER, _config(fleet), lambda: {})
    try:
        assert effort.resolve_provider_off_patch(adapter, PROVIDER) == {"reasoning_effort": "none"}
        prepared: dict[str, Any] = {
            "model": model, "reasoning_effort": "high", "thinking": {"type": "disabled"},
        }
        result = effort.apply_prepared_off_patch(
            prepared, {"reasoning_effort": "off"}, None, adapter, PROVIDER,
        )
        assert result == {"model": model, "reasoning_effort": "none"}
        assert prepared["reasoning_effort"] == "high"
    finally:
        adapter.shutdown()


def _response_body(model: str, stream: bool) -> bytes:
    base: dict[str, Any] = {"id": "chatcmpl-quotio", "model": model, "created": 1}
    if not stream:
        return json.dumps({
            **base, "object": "chat.completion", "usage": USAGE,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
        }).encode()
    chunks = [
        {**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]},
        {**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE},
    ]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


def _adapter_call(
    adapter: PassthroughAdapter, model: str, stream: bool, headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_CollectSink, Mock]:
    response = http.client.HTTPResponse(_MemorySocket(_response_body(model, stream), stream))
    response.begin()
    response.headers["X-Request-Id"] = headers["X-Request-Id"]
    connection = Mock(spec=http.client.HTTPConnection)
    connection.sock = None
    connection.getresponse.return_value = response
    opened = Mock(return_value=connection)
    monkeypatch.setattr(adapter, "_open", opened)
    request: dict[str, Any] = {
        "model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}],
    }
    if stream:
        request["stream_options"] = {"include_usage": True}
    sink = _CollectSink()
    try:
        adapter.handle(path="/v1/chat/completions", request=request,
                       raw_body=json.dumps(request).encode(), headers=headers, sink=sink)
    finally:
        response.close()
        connection.close()
    return sink, opened


def _assert_response(sink: _CollectSink, stream: bool, request_id: str) -> None:
    assert sink.status == 200
    assert {k.lower(): v for k, v in sink.headers}["x-request-id"] == request_id
    payloads = [json.loads(line[5:]) for line in sink.body.splitlines()
                if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"] if stream else [json.loads(sink.body)]
    assert [payload["usage"] for payload in payloads if payload.get("usage")] == [USAGE]
    assert all(payload["id"] == "chatcmpl-quotio" for payload in payloads)
    if stream:
        assert sink.body.endswith(b"data: [DONE]\n\n")


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_usage_and_header_boundary(
    model: str, stream: bool, profile: str, fleet: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "false")
    config = _config(fleet)
    config["trust_profile"] = "external"
    adapter = PassthroughAdapter(PROVIDER, config, lambda: {})
    request_id = f"quotio-{model}-{stream}-{profile or 'standard'}"
    headers = {"X-Request-Id": request_id, "X-Subagent-Id": "coder-quotio"}
    if profile:
        headers["X-Review-Profile"] = profile
    try:
        providers = [{"backend": PROVIDER, "base_url": BASE_URL}]
        assert filter_zero_canon_providers(providers, profile, codex_v2_enabled=True) == providers
        assert should_forward_review_profile("/v1", "external") is False
        assert not adapter._trusts_session_directive()
        with exchange.internal_trace_scope(headers.items()):
            wire = exchange._wire_headers(adapter, headers, 0, False, upstream_headers={})
            sink, opened = _adapter_call(adapter, model, stream, headers, monkeypatch)
        wire_lower = {k.lower(): v for k, v in wire.items()}
        assert wire_lower["x-request-id"] == request_id
        assert not {"x-review-profile", "x-subagent-id", "x-dsh-session-directive"} & wire_lower.keys()
        opened.assert_called_once()
        assert opened.call_args.args[2]["X-Request-Id"] == request_id
        sent = json.loads(opened.call_args.args[1])
        assert sent["model"] == model and sent["stream"] is stream
        if stream:
            assert sent["stream_options"] == {"include_usage": True}
        _assert_response(sink, stream, request_id)
    finally:
        adapter.shutdown()
