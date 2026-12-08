"""Контракты резервного Step 5 через OpenCode Go без сети и чтения ключей."""

from __future__ import annotations

import http.client
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from adapters import ADAPTER_KINDS
from adapters.passthrough_adapter import PassthroughAdapter
from core import passthrough_effort_map as effort
from core import passthrough_exchange as exchange
from core.provider_manifest import validate_manifest
from core.route_attempts import failover_from_mapping, is_route_refusal_status
from core.subbridge_zero_canon import should_forward_review_profile
from core.zero_canon_http import filter_zero_canon_providers
from tests.unit._passthrough_tool_sink import _CollectSink, _MemorySocket

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = "opencode-go-step"
GO_URL = "http://127.0.0.1:10830/go/v1"
USAGE = {"prompt_tokens": 4150, "completion_tokens": 80, "total_tokens": 4230,
         "reasoning_tokens": 17, "cached_tokens": 4096,
         "opencode": {"billing_source": "go-plus"}}


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    """Загружает новый источник каталога."""
    return yaml.safe_load((ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text())


@pytest.fixture(scope="module")
def fleet() -> dict[str, Any]:
    """Загружает результат штатного компилятора."""
    return json.loads((ROOT / "fleet.json").read_text())


def test_manifest_contract(manifest: dict[str, Any]) -> None:
    """Схема, общий пул и явный контракт отключения reasoning согласованы."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((ROOT / "providers.d/_schema/provider-manifest.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(manifest)
    result = validate_manifest(manifest, ADAPTER_KINDS, filename=f"{PROVIDER}.yaml")
    assert result.ok, result.errors
    assert manifest["provider_id"] == PROVIDER
    assert manifest["params"] == {
        "effort_field": "reasoning_effort", "effort_map": {"off": {"reasoning_effort": "none"}},
        "adaptive_whitelist": ["reasoning_effort"], "strip_always": ["thinking"],
    }
    model = manifest["models_overrides"]["step-5"]
    assert model["efforts"] == ["off", "low", "medium", "high", "max"]
    assert "none" not in model["efforts"]
    assert model["default_effort"] == "high"
    assert (model["context_window"], model["max_tokens"]) == (1000000, 65536)
    raw = (ROOT / "providers.d" / f"{PROVIDER}.yaml").read_text()
    assert "efforts: ['off'," in raw and "'off':" in raw
    assert manifest["limits"] == {"max_concurrent": 20, "quota_group": "opencode-go", "timeout_s": 600}
    assert manifest["routing"] == {"weight": 0}
    assert manifest["failover"]["pool"] == "opencode-go"


def test_compiled_routes(fleet: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Тёплый primary сохранён, резерв компилируется с собственными параметрами."""
    model = next(m for m in fleet["models"] if m["id"] == "step-5")
    assert model["backend"] == "qoder-acp"
    routes = model["routing"]["routes"]
    assert len(routes) == 3
    assert {r["backend"]: (r["weight"], r["priority"]) for r in routes} == {
        "qoder-acp": (50, 20), "quotio-opencode-go": (50, 22), PROVIDER: (0, 25),
    }
    backend = fleet["backends"][PROVIDER]
    assert backend["base_url"] == GO_URL
    assert backend["failover_pool"] == "opencode-go"
    assert backend["max_concurrent"] == 20
    assert backend["params"] == manifest["params"]


def test_fleet_projection(fleet: dict[str, Any]) -> None:
    """Реальная проекция парка сводит выделенный backend к общему транспорту."""
    assert fleet["backends"][PROVIDER]["failover_pool"] == "opencode-go"
    step_model = next(m for m in fleet["models"] if m["id"] == "step-5")
    assert step_model["backend"] == "qoder-acp"
    assert {route["backend"] for route in step_model["routing"]["routes"]} == {"qoder-acp", "quotio-opencode-go", PROVIDER}
    path = Path.home() / "work/ai_harness/skils/panel-backends/scripts/model_fleet_routes.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("step_go_fleet_routes", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        projection = module.project_fleet(fleet)
        assert projection.backend_transports[PROVIDER] == "opencode-go"
        assert set(projection.model_routes["step-5"]) == {"qoder-acp", "quotio-opencode-go", "opencode-go"}


def test_off_patch(fleet: dict[str, Any]) -> None:
    """Явный off-патч приоритетнее общего fallback для пути /go/v1."""
    adapter = PassthroughAdapter(PROVIDER, fleet["backends"][PROVIDER], lambda: {})
    try:
        assert effort.resolve_provider_off_patch(adapter, PROVIDER) == {"reasoning_effort": "none"}
        prepared = {"model": "step-5", "reasoning_effort": "high", "thinking": {"type": "disabled"}}
        result = effort.apply_prepared_off_patch(
            prepared, {"reasoning_effort": "off"}, None, adapter, PROVIDER,
        )
        assert result == {"model": "step-5", "reasoning_effort": "none"}
        assert prepared["reasoning_effort"] == "high"
    finally:
        adapter.shutdown()


def _response_body(stream: bool) -> bytes:
    """Готовит независимый ответ upstream с полной телеметрией."""
    base: dict[str, Any] = {"id": "chatcmpl-step-go", "model": "step-5", "created": 1}
    if not stream:
        return json.dumps({**base, "object": "chat.completion", "usage": USAGE,
                           "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                        "finish_reason": "stop"}]}).encode()
    chunks = [
        {**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]},
        {**base, "object": "chat.completion.chunk", "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE},
    ]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


def _adapter_call(
    adapter: PassthroughAdapter, stream: bool, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> tuple[_CollectSink, Mock]:
    """Подменяет только соединение; адаптер обрабатывает настоящий HTTPResponse."""
    response = http.client.HTTPResponse(_MemorySocket(_response_body(stream), stream))
    response.begin()
    response.headers["X-Request-Id"] = "step-go-request"
    connection = Mock(spec=http.client.HTTPConnection)
    connection.sock = None
    connection.getresponse.return_value = response
    opened = Mock(return_value=connection)
    monkeypatch.setattr(adapter, "_open", opened)
    request: dict[str, Any] = {"model": "step-5", "stream": stream,
                               "messages": [{"role": "user", "content": "hi"}]}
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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("profile", ["", "Zero-Canon"])
def test_usage_and_header_boundary(
    stream: bool, profile: str, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Оба режима сохраняют usage и request-id, служебные заголовки остаются внутри."""
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "false")
    config = {k: v for k, v in fleet["backends"][PROVIDER].items()
              if k not in {"api_key_ref", "headers_from_json"}}
    adapter = PassthroughAdapter(PROVIDER, config, lambda: {})
    headers = {"X-Request-Id": "step-go-request", "X-Subagent-Id": "coder-step"}
    if profile:
        headers["X-Review-Profile"] = profile
    try:
        providers = [{"backend": PROVIDER, "base_url": GO_URL}]
        assert filter_zero_canon_providers(providers, profile, codex_v2_enabled=True) == providers
        assert should_forward_review_profile("/go/v1", "") is False
        with exchange.internal_trace_scope(headers.items()):
            wire = exchange._wire_headers(adapter, headers, 0, False, upstream_headers={})
            sink, opened = _adapter_call(adapter, stream, headers, monkeypatch)
        wire_lower = {k.lower(): v for k, v in wire.items()}
        assert wire_lower["x-request-id"] == "step-go-request"
        assert not {"x-review-profile", "x-subagent-id"} & wire_lower.keys()
        opened.assert_called_once()
        assert opened.call_args.args[2]["X-Request-Id"] == "step-go-request"
        sent = json.loads(opened.call_args.args[1])
        if stream:
            assert sent["stream_options"] == {"include_usage": True}
        assert sink.status == 200
        assert dict((k.lower(), v) for k, v in sink.headers)["x-request-id"] == "step-go-request"
        payloads = [json.loads(line[5:]) for line in sink.body.splitlines()
                    if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"] if stream else [json.loads(sink.body)]
        assert [p["usage"] for p in payloads if p.get("usage")] == [USAGE]
        if stream:
            assert sink.body.endswith(b"data: [DONE]\n\n")
    finally:
        adapter.shutdown()


@pytest.mark.parametrize("status", [402, 403])
@pytest.mark.parametrize("marker", ["credit", "subscription", "usage limit", "go usage", "payment"])
def test_go_failover(status: int, marker: str, fleet: dict[str, Any]) -> None:
    """Отказ нового backend классифицируется декларативными маркерами общего пула."""
    policy = failover_from_mapping(fleet["backends"][PROVIDER])
    assert policy.pool == "opencode-go"
    assert policy.statuses == frozenset({402, 403})
    body = json.dumps({"error": {"type": "other_error", "message": marker.upper()}}).encode()
    assert is_route_refusal_status(status, body, extra_statuses=policy.statuses,
                                   extra_error_types=policy.error_types, message_markers=policy.message_markers)
    assert not is_route_refusal_status(status, b'{"error":{"message":"model forbidden"}}',
                                       extra_statuses=policy.statuses, message_markers=policy.message_markers)
