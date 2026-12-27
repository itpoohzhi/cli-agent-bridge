"""Контрактные тесты граничных веток admission, overrides, passthrough policy и retry scope."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field, replace
from typing import cast, final
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

import core.fallback_http_hook as hook
from adapters.passthrough_adapter import PassthroughLimits, relay_sse
from adapters.passthrough_terminal_policy import (
    TerminalCapture,
    _classify,
    observe_stream,
    publish_body,
    stream_facts,
)
from core.fallback_admission import evaluate_route_budget_and_modality
from core.fallback_chain_overrides import PreparedAliasRequest, prepare_alias_request
from core.http_usage import SseUsageMeta, sse_usage_chunk
from core.model_fallback_chain import FallbackCandidate, FallbackCatalog, FallbackChain, empty_catalog
from core.quota_fallback_dispatch import DispatchPorts, DispatchResponse, FallbackDispatcher
from core.multimodal_input_policy import estimate_multimodal_input
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.telemetry_hooks import TelemetryHooksMixin
from core.turn_session_manager import MAX_TURN_TEXT_BYTES


@final
@dataclass
class _StreamOut:
    finish_reason: str | None = None
    terminal_outcome: str | None = None
    useful_output_seen: bool = False
    last_usage: dict[str, object] | None = None
    last_chunk: dict[str, object] | None = None
    terminal_capture: TerminalCapture = field(default_factory=TerminalCapture)
    tool_calls_published: int = 0


@final
class _CaptureSink:
    def __init__(self) -> None:
        self.captured: list[dict[str, object]] = []
    def is_enabled(self) -> bool:
        return True
    def record_request(self, event: dict[str, object]) -> bool:
        self.captured.append(event)
        return True


@final
class _BodyHandler(TelemetryHooksMixin):
    headers: dict[str, str] = {"User-Agent": "ua/1"}
    command: str = "POST"
    path: str = "/v1/chat/completions"
    client_address: tuple[str, int] = ("127.0.0.1", 9887)


def test_fallback_admission_image_status_and_upstream_model() -> None:
    img_req: dict[str, object] = {
        "model": "vision-x",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AA=="},
                    }
                ],
            }
        ],
    }
    cases: tuple[tuple[dict[str, object], str | None], ...] = (
        (
            {"context_window": 100_000, "images": {"status": "disabled"}, "input": ["image"]},
            "image_unsupported",
        ),
        ({"context_window": 100_000, "images": {"status": "supported"}}, None),
        (
            {"context_window": 100_000, "images": {"status": "unknown_val"}, "input": ["image"]},
            None,
        ),
    )
    for model_cfg, expected_err in cases:
        _, err_code, _ = evaluate_route_budget_and_modality(img_req, model_cfg)
        assert err_code == expected_err
    no_flag, err_no_flag, _ = evaluate_route_budget_and_modality(
        {"model": "alias-x", "messages": [{"role": "user", "content": "hi"}]},
        {"context_window": 100_000, "max_tokens": 4096, "upstream_model": "deepseek-chat"},
    )
    assert err_no_flag is None and "max_tokens" not in no_flag
    out, err_code, _ = evaluate_route_budget_and_modality(
        {"model": "alias-x", "messages": [{"role": "user", "content": "hi"}]},
        {
            "context_window": 100_000,
            "max_tokens": 4096,
            "upstream_model": "deepseek-chat",
            "output_budget_injection": True,
        },
    )
    assert err_code is None and out["max_tokens"] == 4096


def test_multimodal_invalid_ratio_and_override_null_chain_or_both_fields() -> None:
    for bad_ratio in (0, -1, float("nan")):
        with pytest.raises(ValueError):
            _ = estimate_multimodal_input({}, chars_per_token=bad_ratio)
    req: dict[str, object] = {"model": "alias", "messages": [{"role": "user", "content": "hi"}]}
    res = prepare_alias_request(req, "alias", None)
    assert res == PreparedAliasRequest(dict(req), 0, 0, 0, 0, "unknown", None)
    assert res.payload is not req
    chain = FallbackChain(
        candidates=(FallbackCandidate("c-1", "subscription", 100_000),),
        declared_context_window=100_000,
        disabled_target="c-1",
        preserve_alias_in_response=True,
        exhausted_status_code=429,
        strip_images=False,
        max_images=None,
        default_output_tokens=1024,
    )
    both = prepare_alias_request(
        {**req, "max_tokens": 100, "max_completion_tokens": 200}, "alias", chain
    )
    assert both.payload["max_tokens"] == 100
    assert "max_completion_tokens" not in both.payload
    assert both.effective_output_limit == 100
    only_mct = prepare_alias_request({**req, "max_completion_tokens": 200}, "alias", chain)
    assert only_mct.payload["max_completion_tokens"] == 200
    assert "max_tokens" not in only_mct.payload
    assert only_mct.effective_output_limit == 200


def test_passthrough_terminal_policy_classify_usage_and_publish() -> None:
    choice: dict[str, object] = {"delta": {"reasoning_content": "r"}, "finish_reason": "length"}
    exhausted = _classify(
        choice, {"completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 10}}
    )
    # reasoning_content="r" was already streamed out (reasoning_seen) -> F-002:
    # replay_safe must stay False even though the turn reclassifies as exhausted.
    assert exhausted.outcome == "reasoning_budget_exhausted" and exhausted.replay_safe is False
    zero_tok = _classify(
        choice, {"completion_tokens": 0, "completion_tokens_details": {"reasoning_tokens": 0}}
    )
    assert zero_tok.outcome != "reasoning_budget_exhausted"
    out = _StreamOut()
    observe_stream(out, {"choices": [], "usage": None})
    assert out.last_usage is None
    observe_stream(out, {"choices": [], "usage": {"prompt_tokens": 3}})
    observe_stream(out, {"choices": [], "usage": {"completion_tokens": 5}})
    assert out.last_usage == {"prompt_tokens": 3, "completion_tokens": 5}
    observe_stream(out, {"choices": [], "usage": {"other": 1}})
    assert out.last_usage == {"prompt_tokens": 3, "completion_tokens": 5}
    out_unpub = _StreamOut(
        finish_reason="tool_calls",
        terminal_capture=TerminalCapture(tools_seen=True),
        tool_calls_published=0,
    )
    assert stream_facts(out_unpub).tool_call_count == 1
    out_pub = _StreamOut(
        finish_reason="tool_calls",
        terminal_capture=TerminalCapture(tools_seen=True),
        tool_calls_published=2,
    )
    assert stream_facts(out_pub).tool_call_count == 2
    handler = _BodyHandler()
    assert publish_body(handler, b"{}") is None
    assert publish_body(handler, b"bad") is None


def test_request_retry_scope_merge_tool_validation_guards() -> None:
    scope = RequestRetryScope(
        RequestRetryFlags(), "/v1/chat/completions", "deepseek-v4.1-flash", "high"
    )
    assert scope._merge_tool({"index": "bad", "function": {"name": "f", "arguments": "{}"}}) is False
    assert scope._merge_tool({"index": 0, "function": "bad"}) is False
    assert scope._merge_tool({"index": 0, "function": {"name": 123, "arguments": "{}"}}) is False
    oversized = "x" * (MAX_TURN_TEXT_BYTES + 10)
    assert scope._merge_tool({"index": 0, "function": {"name": "f", "arguments": oversized}}) is False
    scope.begin_attempt()
    assert scope._merge_tool({"index": 0, "function": {"name": "f", "arguments": "{}"}}) is True
    assert scope._valid_tools() is True


def test_telemetry_hooks_publish_body_records_finish_reason() -> None:
    sink = _CaptureSink()
    handler = _BodyHandler()
    handler.set_telemetry_sink(sink)
    handler._telemetry_begin()
    body = json.dumps(
        {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3},
        }
    ).encode()
    facts = publish_body(handler, body)
    assert facts is not None
    assert facts.outcome == "success"
    assert facts.finish_reason == "stop"
    assert (handler._req_meta or {}).get("finish_reason") == "stop"
    assert (handler._req_meta or {}).get("terminal_outcome") == "success"
    handler._record_telemetry(status_code=200)
    assert len(sink.captured) == 1
    event = sink.captured[0]
    assert event["finish_reason"] == "stop"
    assert event["terminal_outcome"] == "success"
    assert event["prompt_tokens"] == 2
    assert event["completion_tokens"] == 3


@pytest.fixture
def _edge_catalog() -> FallbackCatalog:
    chain = FallbackChain(
        candidates=(FallbackCandidate("target", "subscription", 100_000),),
        declared_context_window=100_000, disabled_target="target",
        preserve_alias_in_response=True, exhausted_status_code=429,
        strip_images=True, default_output_tokens=128,
    )
    return replace(empty_catalog(env={}), chains={"alias": chain})


def test_sse_usage_absent_and_legacy_positive() -> None:
    meta = SseUsageMeta("id", 1, "alias", "stop")
    legacy = Mock(return_value={"prompt_tokens": 2, "completion_tokens": 3})
    assert sse_usage_chunk({"usage": None}, meta, legacy) is None
    assert sse_usage_chunk({}, meta, legacy) is None
    legacy.assert_not_called()
    chunk = sse_usage_chunk({"usage": {"input_tokens": 2, "output_tokens": 3}}, meta, legacy)
    legacy.assert_called_once_with(2, 3, None)
    assert chunk is not None and chunk.startswith("data: ") and chunk.endswith("\n\n")
    assert json.loads(chunk[6:])["usage"] == {"prompt_tokens": 2, "completion_tokens": 3}


async def test_disabled_fallback_prepares_only_known_alias(_edge_catalog: FallbackCatalog) -> None:
    send = AsyncMock(return_value=DispatchResponse(status_code=200))
    ports = DispatchPorts(send=send, breaker=Mock(), record_start_failure=Mock())
    dispatcher = FallbackDispatcher(_edge_catalog, ports, {"BRIDGE_MODEL_FALLBACK_ENABLED": "false"})
    for alias, expected_limit in (("alias", 128), ("unknown-alias", 9999999)):
        request: dict[str, object] = {"model": alias, "max_tokens": 9999999, "messages": []}
        response = await dispatcher.dispatch(request)
        sent, timeout = cast(tuple[dict[str, object], None], send.call_args.args)
        assert sent["max_tokens"] == expected_limit and timeout is None
        assert sent["model"] == ("target" if alias == "alias" else alias)
        assert request["max_tokens"] == 9999999
        assert response.status_code == 200
    assert send.await_count == 2


@pytest.mark.parametrize("code", ["invalid_output_limit", "image_unsupported"])
async def test_http_hook_json_admission_and_sse(
    monkeypatch: pytest.MonkeyPatch, _edge_catalog: FallbackCatalog, code: str,
) -> None:
    with pytest.raises(OSError, match="invalid upstream JSON payload"):
        _ = hook._decode_json_body(b"{", 200)
    assert hook._decode_json_body(b"{", 400) == hook._decode_json_body(b"[]", 200) == {}
    assert hook._decode_json_body(b'{"ok": true}', 200) == {"ok": True}
    monkeypatch.setattr(hook, "_catalog", lambda: _edge_catalog)
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "false")
    assert hook.is_alias_request({"model": "alias"}) is False
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    assert hook.is_alias_request({"model": " alias "}) is True
    assert hook.is_alias_request({"model": "unknown-alias"}) is False
    assert hook.is_alias_request({"model": None}) is False
    monkeypatch.setattr(hook, "select_fallback_route", Mock())
    monkeypatch.setattr(hook, "_prepare_candidate", Mock(return_value=("target", {}, code, None)))
    host, sink, upstream = Mock(), Mock(), Mock()
    host.configure_mock(**{"_HandlerSink.return_value": sink, "_QUOTA_CB_CACHE.is_blocked.return_value": False})
    await hook._serve(Mock(), {"model": "alias", "messages": []}, host, upstream, None)
    upstream.assert_not_called()
    status, headers = cast(tuple[int, list[tuple[str, str]]], sink.method_calls[0].args)
    assert status == 400 and dict(headers)["Content-Type"] == "application/json"
    assert dict(headers)["x-bridge-fallback-attempts"] == ("1" if code == "invalid_output_limit" else "0")
    error = cast(dict[str, object], json.loads(cast(bytes, sink.method_calls[-1].args[0]))["error"])
    assert error["code"] == code
    expected = {"message": "Invalid output limit"} if code == "invalid_output_limit" else {
        "attempts": [{"candidate": "target", "reason": code, "local": True}]}
    assert error.items() >= expected.items()
    close = AsyncMock()
    stream = MagicMock(__aiter__=Mock(side_effect=OSError("private upstream detail")), aclose=close)
    sink.reset_mock()
    await hook._write_response(sink, DispatchResponse(status_code=201, stream=stream), "alias")
    assert sink.method_calls[0].args == (201, [("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache")])
    frame = cast(bytes, sink.method_calls[-1].args[0])
    assert b"upstream stream failed" in frame and b"private upstream detail" not in frame
    assert frame.split(b"\n\n")[-2:] == [b"data: [DONE]", b""]
    assert frame.count(b"data: [DONE]") == 1
    close.assert_awaited_once()


@pytest.mark.parametrize("error", [None, {}, False, {"code": "boom", "message": "failed"}])
def test_relay_error_presence_with_choices(error: object) -> None:
    chunk: dict[str, object] = {"error": error, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    raw = ("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode()
    frames: list[bytes] = []
    outcome = relay_sse(io.BytesIO(raw).readline, frames.append, tool_schemas=None, limits=PassthroughLimits())
    assert outcome.error_emitted is (error is not None)
    assert outcome.done is True
    assert b"data: [DONE]\n\n" in b"".join(frames)
