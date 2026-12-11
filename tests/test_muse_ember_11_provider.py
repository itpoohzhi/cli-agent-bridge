"""Регрессии каталога Ember 1.1 и телеметрии Muse на HTTP-проводе."""

# Проверяем внутренние HTTP-швы без запуска сервера.
# pyright: reportPrivateUsage=false
from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from dataclasses import dataclass
from typing import Protocol, TypedDict, cast
from unittest.mock import Mock

import pytest
import yaml

import server
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from core.subbridge_zero_canon import (
    review_profile_from_headers,
    should_forward_review_profile,
)
from core.turn_usage import TurnUsage, normalize_usage_update

ROOT = Path(__file__).resolve().parents[1]
MODEL = "muse-ember-1.1"
EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]
EXPECTED_USAGE = {
    "prompt_tokens": 19383,
    "completion_tokens": 296,
    "total_tokens": 19679,
    "prompt_tokens_details": {"cached_tokens": 19060},
    "completion_tokens_details": {"reasoning_tokens": 209},
}


class Model(TypedDict):
    id: str
    backend: str
    name: str
    efforts: list[str]
    default_effort: str
    context_window: int
    max_tokens: int
    policy_lines: list[int]
    input: list[str]
    images: dict[str, object]

class Manifest(TypedDict):
    provider_id: str
    family_rule: dict[str, dict[str, str]]
    models_overrides: dict[str, Model]
    fingerprint: dict[str, str]
class Fleet(TypedDict):
    models: list[Model]

class Output(TypedDict):
    state: str
    backend_kind: str
    text: str
    reasoning: str
    tool_calls: list[object]
    turn_usage: TurnUsage
    usage: dict[str, int | None]
class WireBody(TypedDict):
    model: str
    usage: dict[str, object]

@dataclass
class Trace:
    request_id: str
    subagent_id: str = "ember-11"
    subagent_role: str | None = None

class HandlerContract(Protocol):
    wfile: io.BytesIO
    headers: dict[str, str]
    _review_profile: str
    _trace: Trace
    _headers_already_sent: bool
    _response_status: int | None
    _error_body: Mock
    _reserve_delivery: Mock
    _current_lease: Mock
    connection: Mock
    send_response: Mock
    send_header: Mock
    _telemetry_usage: Mock
    _dispatch: Callable[..., Output]
    _emit: Callable[[str], bool]

    def _serve_json_body(self, ctx: dict[str, object]) -> None: ...
    def _serve_sse_body(self, ctx: dict[str, object]) -> None: ...

def test_ember_11_manifest_and_compiled_catalog() -> None:
    """Новая модель сохраняет контракт каталога и возможность отката на 1.0."""
    manifest = cast(Manifest, yaml.safe_load((ROOT / "providers.d/muse.yaml").read_text()))
    fleet = cast(Fleet, json.loads((ROOT / "fleet.json").read_text()))
    models = {model["id"]: model for model in fleet["models"]}
    overrides = manifest["models_overrides"]
    assert manifest["provider_id"] == "muse"
    assert manifest["family_rule"]["exact_map"][MODEL] == "Meta"
    assert "muse-ember-1.0" in overrides and "muse-ember-1.0" in models
    assert list(overrides).index(MODEL) == list(overrides).index("muse-ember-1.0") + 1
    assert models[MODEL]["backend"] == "muse"
    for model in (overrides[MODEL], models[MODEL]):
        assert model["name"] == "Muse Ember 1.1 (Muse Meta bridge)"
        assert model["efforts"] == EFFORTS
        assert model["default_effort"] == "high"
        assert model["context_window"] == 1048576
        assert model["max_tokens"] == 131072
        assert model["policy_lines"] == [321]
        assert model["images"]["status"] == "confirmed"
        assert model["images"]["cli_registry"] == "explicit_supported"
        assert model["images"]["method"] == "msp-inline-image"
        proof = model["images"]["proof"]
        assert isinstance(proof, dict)
        assert proof["method"] == "msp-inline-image"
        assert proof["impl_version"] == 1
        assert proof["binary_sha256"] == manifest["fingerprint"]["binary_sha256"]
        assert proof["efforts_proven"] == EFFORTS
        assert proof["formats"] == ["image/png"]
    assert overrides[MODEL]["input"] == ["text", "image"]
    assert models[MODEL]["input"] == ["text", "image"]
    assert manifest["fingerprint"]["binary_sha256"] == (
        "ffb95b823e2a71f49ce98f9ddcb7cd7c731b77615aae9f5f253819c69453079f"
    )


def _muse_output() -> Output:
    """Декодирует настоящий MSP-кадр и нормализует все счётчики токенов."""
    chunk = MuseMspDriver().decode_line(json.dumps({
        "jsonrpc": "2.0", "method": "turn/completed", "params": {
            "text": "PONG", "usage": {
                "inputTokens": 19383, "outputTokens": 296,
                "cachedTokens": 19060, "reasoningTokens": 209,
            },
        },
    }))
    assert chunk is not None and chunk.is_terminal and chunk.usage is not None
    assert chunk.text == "PONG"
    usage = normalize_usage_update(chunk.usage).usage
    assert usage is not None
    assert usage.prompt_tokens == 19383 and usage.completion_tokens == 296
    assert usage.cache_read_tokens == 19060 and usage.reasoning_tokens == 209
    return {
        "state": "done", "backend_kind": "stdio_resident", "text": chunk.text,
        "reasoning": "checked", "tool_calls": [], "turn_usage": usage,
        "usage": {"input_tokens": usage.prompt_tokens, "output_tokens": usage.completion_tokens,
                  "cache_read_tokens": usage.cache_read_tokens, "reasoning_tokens": usage.reasoning_tokens},
    }


def _handler(profile: str | None, request_id: str) -> HandlerContract:
    """Создаёт реальный HTTP-обработчик с изолированными транспортом и учётом."""
    handler = cast(HandlerContract, cast(object, object.__new__(server.Handler)))
    handler.wfile = io.BytesIO()
    handler.headers = {"X-Request-Id": request_id}
    if profile:
        handler.headers["X-Review-Profile"] = profile
    handler._review_profile = review_profile_from_headers(handler.headers)
    handler._trace = Trace(request_id)
    handler._headers_already_sent = False
    handler._response_status = None
    for attr in ("_zero_canon_admission", "_zero_canon_completion", "_context_pruned", "_active_managed_turn"):
        setattr(handler, attr, None)
    for attr in ("send_response", "send_header", "end_headers", "_record_turn_outcome",
                 "_telemetry_note", "_telemetry_error", "_telemetry_usage"):
        setattr(handler, attr, Mock())
    handler._error_body = Mock(return_value=None)
    handler._reserve_delivery = Mock(return_value=None)
    handler._current_lease = Mock(return_value=Mock())
    handler.connection = Mock(gettimeout=Mock(return_value=10.0))
    return handler


@pytest.mark.parametrize("profile", [None, "Zero-Canon"])
@pytest.mark.parametrize("stream", [False, True])
def test_muse_wire_usage_and_request_correlation(profile: str | None, stream: bool) -> None:
    """Обе ветки профиля сохраняют usage, request_id и SSE include_usage."""
    request_id = f"req-ember11-{profile or 'standard'}-{stream}"
    handler = _handler(profile, request_id)
    assert handler._review_profile == ("zero-canon" if profile else "standard")
    output = _muse_output()
    frames: list[str] = []

    def dispatch(ctx: dict[str, object], _keepalive: object, writer: Callable[[str, str], bool] | None = None) -> Output:
        assert ctx["model"] == MODEL and ctx["backend"] == "muse"
        assert handler._trace.request_id == handler.headers["X-Request-Id"]
        if writer:
            assert writer("content", output["text"])
        return output

    handler._dispatch = dispatch
    def emit(frame: str) -> bool:
        frames.append(frame)
        return True

    handler._emit = emit
    ctx = {"model": MODEL, "backend": "muse", "effort": "high", "include_usage": True}
    if stream:
        handler._serve_sse_body(ctx)
        assert frames[-1] == "data: [DONE]\n\n"
        bodies = [cast(WireBody, json.loads(frame[6:])) for frame in frames if frame.startswith("data: {")]
        usage_bodies = [body for body in bodies if "usage" in body]
        assert len(usage_bodies) == 1
        body = usage_bodies[0]
    else:
        handler._serve_json_body(ctx)
        body = cast(WireBody, json.loads(handler.wfile.getvalue()))
    cast(Mock, handler.send_response).assert_called_once_with(200)
    cast(Mock, handler.send_header).assert_any_call("X-Request-Id", request_id)
    assert body["model"] == MODEL
    assert body["usage"] == EXPECTED_USAGE
    cast(Mock, handler._telemetry_usage).assert_called_once_with(output["usage"])


@pytest.mark.parametrize("path", ["/muse/v1", "/v1", "/sg-muse/v1", "/go/v1", "/muse-external/v1"])
@pytest.mark.parametrize("trust", ["", "local", "external"])
def test_review_profile_trust_boundary(path: str, trust: str) -> None:
    """Заголовок разрешён только локальным суб-мостам внутри границы доверия."""
    expected = trust != "external" and path in {"/muse/v1", "/v1"}
    assert should_forward_review_profile(path, trust) is expected
