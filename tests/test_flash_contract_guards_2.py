"""Boundary contracts for terminal usage, fallback admission and retry delivery."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast, final
from unittest.mock import Mock

import pytest

from adapters.passthrough_adapter import PassthroughLimits, _SseRelay
from adapters.passthrough_terminal_policy import publish_body
from core import fallback_http_hook as hook
from core import quota_fallback_dispatch as dispatch
from core.backend_adapter import TurnResult
from core.fallback_admission import evaluate_route_budget_and_modality
from core.fallback_chain_overrides import (
    PreparedAliasRequest,
    collect_local_rejections,
    prepare_alias_request,
    retry_after_seconds,
)
from core.fallback_route_select import SelectedFallbackRoute
from core.http_usage import SseUsageMeta, error_wire_usage, terminal_chunk_metadata
from core.model_fallback_chain import FallbackCandidate, FallbackChain, empty_catalog, load_chains
from core.quota_fallback_dispatch import DispatchPorts, FallbackDispatcher
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope, semantic_frame
from core.request_retry_sink import RequestAttemptSink, native_result
from core.usage_log import _resolve_event_id


@final
class _Sink:
    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self.writes: list[bytes] = []

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.status, self.headers = status, dict(headers)

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_terminal_choice_usage_quota_rules_and_usage_log_event_key(tmp_path: Path) -> None:
    usage = {"prompt_tokens": 3, "completion_tokens": 4}
    usage_hook = Mock()
    handler = SimpleNamespace(_telemetry_usage=usage_hook)
    facts = publish_body(handler, json.dumps({"choices": [{
        "message": {"content": "ok"}, "usage": usage, "finish_reason": "stop",
    }]}).encode())
    assert facts is not None and facts.outcome == "success"
    usage_hook.assert_called_once_with(usage)
    path = tmp_path / "rules.yaml"
    for patterns in ("[123]", '"not-a-list"'):
        _ = path.write_text(f"quota_rules:\n  body_patterns: {patterns}\nchains: {{}}\n")
        with pytest.raises(ValueError, match="body_patterns.*list of strings"):
            _ = load_chains(tmp_path, env={})
    for event_id in (123, ""):
        row = {"event_id": event_id, "request_id": "request-1"}
        assert _resolve_event_id(row, fallback_request_id=True) == "request-1"
        assert _resolve_event_id(row, fallback_request_id=False) is None


def test_admission_both_fields_and_image_compaction_stripping_plus_hook_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request: dict[str, object] = {"model": "a", "max_tokens": 100,
        "max_completion_tokens": 200, "messages": [{"role": "user", "content": "hi"}]}
    out, err, _ = evaluate_route_budget_and_modality(
        request, {"context_window": 100_000, "max_tokens": 500})
    assert err is None and out["max_tokens"] == 100
    assert "max_completion_tokens" not in out
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    request = {"model": "a", "messages": [{"role": "user", "content": [image]}]}
    model = {"context_window": 100_000, "max_tokens": 65_536, "supports_images": False}
    out, err, _ = evaluate_route_budget_and_modality(request, model, is_compaction=True)
    assert err is None and "image_url" not in json.dumps(out)
    assert image["image_url"]["url"] not in json.dumps(out)
    chain = FallbackChain(candidates=(FallbackCandidate("target", "subscription", 100_000),),
        declared_context_window=100_000, disabled_target="target",
        preserve_alias_in_response=True, exhausted_status_code=429)
    catalog = replace(empty_catalog(env={}), chains={"a": chain})
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setattr(hook, "_catalog", lambda: catalog)
    selected = SelectedFallbackRoute(Mock(), model, True)
    route = Mock(return_value=selected)
    monkeypatch.setattr(hook, "select_fallback_route", route)
    sink, upstream = _Sink(), Mock()
    strip, reply = Mock(), Mock()
    handler = SimpleNamespace(headers={}, _trace=None, _reply_error=reply)
    host = SimpleNamespace(_HandlerSink=Mock(return_value=sink), _auth_ok=Mock(return_value=True),
        _trace_headers=Mock(return_value=[]), resolve_target_model=Mock(return_value="target"),
        _QUOTA_CB_CACHE=SimpleNamespace(is_blocked=Mock(return_value=False)),
        _strip_passthrough_env=strip, _PENALTY_TRACKER=Mock())
    assert hook.dispatch(handler, request, host, upstream) is True
    route.assert_called_once()
    upstream.assert_not_called()
    strip.assert_not_called()
    reply.assert_not_called()
    assert sink.status == 400 and sink.headers["x-bridge-fallback-attempts"] == "0"
    assert b'"code": "image_unsupported"' in sink.writes[-1]


def test_retry_scope_extra_choice_key_non_dict_delta_and_sink_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert semantic_frame(b'data: {"choices": [{"delta": {}, "extra_key": 1}]}\n\n') is True
    scope = RequestRetryScope(RequestRetryFlags(empty_result_detection_enabled=True),
                              "/v1/chat/completions", "m", "")
    scope.observe(b'data: {"choices": [{"delta": "not-a-dict"}]}\n\n')
    assert scope.content_committed is True
    scope = RequestRetryScope(scope.flags, scope.endpoint, scope.model, scope.effort)
    inner = _Sink()
    monkeypatch.setenv("BRIDGE_SSE_SCAN_MAX_FRAME_BYTES", "8")
    sink = RequestAttemptSink(inner, scope)
    sink.start(200, [("Content-Type", "text/event-stream")])
    oversized = b"data: " + b"x" * 32
    sink.write(oversized)
    assert sink._scan_overflow is True and scope.content_committed is True
    continuation = b"y" * 32 + b"\n"
    sink.write(continuation)
    assert sink._scan_overflow is True and sink._scan_tail == b"\n"
    assert sink._forward_frames is False
    assert inner.writes[-1] == continuation
    assert b"".join(inner.writes) == oversized + continuation
    sink.write(b"\n")
    assert sink._scan_overflow is False and sink._scan_tail == b""
    unsafe = RequestRetryScope(scope.flags, scope.endpoint, scope.model, scope.effort)
    unsafe.replay_safe = False
    result = Mock(return_value=None)
    monkeypatch.setattr(RequestRetryScope, "result", result)
    unsafe_sink = RequestAttemptSink(Mock(), unsafe)
    assert unsafe.content_committed is False and unsafe.replay_safe is False
    unsafe_sink.finish()
    native_result(SimpleNamespace(_request_retry_scope=unsafe), TurnResult(state="done"))
    result.assert_not_called()
    assert unsafe.content_committed is False


def _legacy(_i: object, _o: object, _c: object) -> dict[str, object] | None:
    return None


def _cnt(_v: object) -> int:
    return 0


async def test_http_usage_metadata_native_none_and_finish_attempt_200() -> None:
    meta = SseUsageMeta(completion_id="r1", created=1, shown_model="m", finish_reason=None)
    chunk = terminal_chunk_metadata(meta, {"finish_reason": ""})
    choices = cast(list[dict[str, object]], chunk["choices"])
    assert choices[0].get("finish_reason") is None
    assert error_wire_usage(
        {"usage": None}, legacy_wire_fn=_legacy, counter_fn=_cnt
    ) is None
    native_result(SimpleNamespace(_request_retry_scope=None), TurnResult(state="done"))
    flags = RequestRetryFlags(empty_result_detection_enabled=True)
    unsafe = RequestRetryScope(flags, "/v1/chat/completions", "m", "")
    unsafe.flags = replace(flags, empty_result_detection_enabled=False)
    native_result(SimpleNamespace(_request_retry_scope=unsafe), TurnResult(state="done"))
    chain = FallbackChain(candidates=(FallbackCandidate("m1", "subscription", 100_000),),
        declared_context_window=100_000, disabled_target="m1",
        preserve_alias_in_response=True, exhausted_status_code=429)
    catalog = replace(empty_catalog(env={}), chains={"al": chain})
    ports = DispatchPorts(send=Mock(), breaker=Mock(), record_start_failure=Mock())
    dispatcher = FallbackDispatcher(catalog, ports, env={})
    for status, label in ((200, "ok"), (300, "http_300")):
        run = dispatch._Run("al", chain, 100.0)
        ready = dispatch._Ready(dispatch.DispatchResponse(status_code=status))
        assert await dispatcher._finish_attempt(ready, run, "m1") is ready
        assert run.attempts[-1] == ("m1", label)


def test_budget_explicit_cap_backed_unknown_bound_not_truncated_to_default() -> None:
    request = {"model": "m", "max_tokens": 80_000,
        "messages": [{"role": "user", "content": "hi"}]}
    model = {"context_window": 200_000, "max_tokens": 100_000}
    out, err, _ = evaluate_route_budget_and_modality(
        request, model, enforce_headroom=False, is_compaction=False)
    assert err is None and out["max_tokens"] == 80_000


def test_collect_local_rejections_reports_budget_exhausted_before_window_check() -> None:
    prep = PreparedAliasRequest(
        payload={}, image_count=0, omitted_image_count=0, retained_image_count=0,
        estimated_input_tokens=10, estimate_provenance="structural",
        effective_output_limit=None, budget_error_code="context_budget_exhausted")
    chain = FallbackChain(candidates=(FallbackCandidate("c1", "subscription", 1000),),
        declared_context_window=1000, disabled_target="c1",
        preserve_alias_in_response=True, exhausted_status_code=429)
    out = collect_local_rejections(chain, prep, selected=(), blocked=())
    assert out[0]["reason"] == "context_budget_exhausted"


def test_retry_after_seconds_non_integer_max_s_floors_via_int_branch() -> None:
    assert retry_after_seconds([5.0], 0.0, 10.0, 2.5) == 2


def test_prepare_alias_request_target_model_narrows_window_to_budget_exhausted() -> None:
    chain = FallbackChain(
        candidates=(FallbackCandidate("c-big", "subscription", 1_000_000),
            FallbackCandidate("c-small", "subscription", 50)),
        declared_context_window=1_000_000, disabled_target="c-big",
        preserve_alias_in_response=True, exhausted_status_code=429)
    request = {"model": "a", "messages": [{"role": "user", "content": "hello world " * 20}]}
    prep = prepare_alias_request(request, "a", chain, target_model="c-small")
    assert prep.budget_error_code == "context_budget_exhausted"


def test_retry_scope_merge_tool_rejects_non_mapping_call() -> None:
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    assert scope._merge_tool("not-a-dict") is False


def test_sse_relay_terminal_error_event_writes_done_and_returns_true() -> None:
    written: list[bytes] = []
    relay = _SseRelay(written.append, None, PassthroughLimits(), {})
    raw = b"event: error\ndata: {}\n\n"
    chunk: dict[str, object] = {"error": {"terminal": True}}
    assert relay._handle_chunk(raw, chunk) is True
    assert written[-1] == b"data: [DONE]\n\n"


def test_opt_bool_validation_and_model_output_field_override(tmp_path: Path) -> None:
    yaml_text = "\n".join((
        "chains:\n  a:\n    declared_context_window: 100000\n    strip_images: 'yes'",
        "    candidates:\n      - {model: m1, cost_class: subscription, context_window: 100000}",
        "      - {model: m2, cost_class: paid, context_window: 100000}",
    ))
    _ = (tmp_path / "bad.yaml").write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ValueError, match="strip_images must be boolean"):
        _ = load_chains(tmp_path)
    request: dict[str, object] = {
        "model": "custom", "messages": [{"role": "user", "content": "hi"}],
    }
    model: dict[str, object] = {
        "context_window": 100_000, "max_tokens": 4096,
        "output_field": "max_completion_tokens", "output_budget_injection": True,
    }
    out, err, _ = evaluate_route_budget_and_modality(request, model)
    assert err is None and out.get("max_completion_tokens") == 4096 and "max_tokens" not in out


def test_semantic_frame_tool_role_and_non_list_choices_commit() -> None:
    assert semantic_frame(b'data: {"choices": [{"delta": {"role": "tool"}}]}\n\n') is True
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "")
    scope.observe(b'data: {"choices": 123}\n\n')
    assert scope.content_committed is True


def test_budget_context_boundary_65536_explicit_zero_safety_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # F-006/F-008: the undocumented ctx<=65536 -> safety_margin=0 shortcut was
    # removed from core/fallback_admission.py; small context windows now need
    # an explicit opt-in, matching the pattern used elsewhere in this suite.
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "0")
    request: dict[str, object] = {"model": "custom", "messages": [{"role": "user", "content": "hi"}]}
    model: dict[str, object] = {"context_window": 65_536, "max_tokens": 60_000, "output_budget_injection": True}
    out, err, _ = evaluate_route_budget_and_modality(request, model)
    assert err is None and out["max_tokens"] == 60_000


def test_dispatch_invalid_output_limit_returns_early_without_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = FallbackChain(candidates=(FallbackCandidate("target", "subscription", 100_000),),
        declared_context_window=100_000, disabled_target="target",
        preserve_alias_in_response=True, exhausted_status_code=429)
    monkeypatch.setenv("BRIDGE_MODEL_FALLBACK_ENABLED", "true")
    monkeypatch.setattr(hook, "_catalog", lambda: replace(empty_catalog(env={}), chains={"a": chain}))
    route = Mock()
    monkeypatch.setattr(hook, "select_fallback_route", route)
    sink, upstream = _Sink(), Mock()
    handler = SimpleNamespace(headers={}, _trace=None, _reply_error=Mock())
    factory = Mock(return_value=sink)
    host = SimpleNamespace(_HandlerSink=factory, _auth_ok=Mock(return_value=True),
        _trace_headers=Mock(return_value=[]), _QUOTA_CB_CACHE=Mock(), _PENALTY_TRACKER=Mock())
    request: dict[str, object] = {"model": "a", "extra_body": {"max_tokens": -1}, "messages": [{"role": "user", "content": "hi"}]}
    assert hook.dispatch(handler, request, host, upstream) is True
    factory.assert_called_once()
    route.assert_not_called()
    upstream.assert_not_called()
    assert sink.status == 400 and sink.headers["x-bridge-fallback-attempts"] == "0"
    assert len(sink.writes) == 1 and b'"code": "invalid_output_limit"' in sink.writes[0]
