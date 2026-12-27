"""Edge branches in terminal facts, fallback admission, retry safety and relay."""

from __future__ import annotations

# Direct observation is intentional for the malformed tool fragment regression.
# pyright: reportPrivateUsage=false

from http.client import HTTPResponse
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from adapters.passthrough_adapter import (
    PassthroughAdapter, PassthroughLimits, ResponseSink, _SseRelay,
)
from adapters.passthrough_terminal_policy import _classify, is_terminal_error_event
from core.fallback_admission import (
    build_fallback_admission_report,
    evaluate_route_budget_and_modality,
)
from core.model_fallback_chain import FallbackCandidate, FallbackCatalog, FallbackChain
from core.fallback_chain_overrides import (
    PreparedAliasRequest, collect_local_rejections, prepare_alias_request,
)
from core.multimodal_input_policy import (
    OMITTED_IMAGE_PLACEHOLDER,
    prepare_multimodal_compaction_request,
)
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.quota_fallback_dispatch import DispatchPorts, DispatchResponse, FallbackDispatcher
from core.turn_terminal_facts import (
    classify_turn_terminal_outcome, evaluate_stream_liveness, extract_finish_reason_tail,
)
from core.usage_log import _extract_event_key


def test_terminal_facts_empty_choices_empty_reasoning_and_error_event() -> None:
    assert classify_turn_terminal_outcome([
        {"choices": []},
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
    ]).outcome == "success"
    assert classify_turn_terminal_outcome([
        {"choices": [{"delta": {"reasoning_content": ""}}]},
    ]).outcome == "unknown_abort"
    assert is_terminal_error_event(
        b"event: message\ndata: {}\n", {"error": {"terminal": True}},
    ) is False
    assert is_terminal_error_event(
        b"event: error\ndata: {}\n", {"error": {"terminal": True}},
    ) is True
    assert extract_finish_reason_tail(b'{"finish_reason": null}') is None
    assert extract_finish_reason_tail(b'{"finish_reason":"stop"}') == "stop"
    timeline = [SimpleNamespace(at_s=t, is_upstream_progress=p) for t, p in (
        (0.0, True), (2.0, False), (4.0, True), (6.0, False),
    )]
    live = evaluate_stream_liveness(timeline, idle_timeout_s=3.0)
    assert live.survived is True and live.last_upstream_progress_s == 4.0


def test_admission_validation_headroom_and_multimodal_chain() -> None:
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report("a", [{"candidate": 123, "reason": "ok"}], 0)
    _out, err, _msg = evaluate_route_budget_and_modality(
        {"model": "a", "messages": [{"role": "user", "content": "a" * 1000}]},
        {"context_window": 10, "max_tokens": 5},
        enforce_headroom=True, is_compaction=False,
    )
    assert err is not None
    cat = FallbackCatalog(
        chains=MappingProxyType({"al": FallbackChain(
            candidates=(FallbackCandidate("m1", "subscription", 4),),
            declared_context_window=4, disabled_target="m1",
            preserve_alias_in_response=True, exhausted_status_code=429,
            default_output_tokens=1,
        )}),
        quota_rules=MappingProxyType({}), max_hops=1, total_budget_s=10.0,
        attempt_first_byte_timeout_s=5.0, chars_per_token=3.0, allow_paid=False,
    )
    def is_blocked(_m: str) -> bool:
        return False

    def record_429(*_args: object) -> None:
        pass

    breaker = SimpleNamespace(is_blocked=is_blocked, record_429=record_429)
    assert cat.select_candidates("al", {"messages": [{
        "role": "user", "content": [{"type": "text", "text": "x" * 60}],
    }]}, breaker) == ()
    selected = cat.select_candidates(
        "al", {"messages": [{"role": "assistant", "content": None}]}, breaker,
    )
    assert tuple(candidate.model for candidate in selected) == ("m1",)
    with pytest.raises(ValueError, match="max_tokens must be a nonnegative integer"):
        _ = cat.select_candidates("al", {"max_tokens": -1, "messages": []}, breaker)


def test_retry_scope_mixed_tools_and_commit_latches_replay() -> None:
    s1 = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    s1._observe_tools([
        {"index": 0, "function": {"name": "ok", "arguments": "{}"}},
        {"index": "bad"},
    ])
    assert s1.tool_fragment_open is True
    s2 = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    s2.commit()
    s2.observe(b"".join((
        b'data: {"choices":[{"delta":{"reasoning_content":"r"},',
        b'"finish_reason":"length"}],"usage":{"completion_tokens":10,',
        b'"completion_tokens_details":{"reasoning_tokens":10}}}\n\n',
    )))
    assert s2.terminal_facts().replay_safe is False


def test_terminal_tool_fragments_missing_reasoning_usage_and_image_string() -> None:
    chunks: list[dict[str, object]] = []
    for name, args, finish in (("read_file", '{"a":', None), ("", '1}', "tool_calls")):
        chunks.append({"choices": [{
            "delta": {"tool_calls": [{"index": 0, "function": {
                "name": name, "arguments": args,
            }}]}, "finish_reason": finish,
        }]})
    facts = classify_turn_terminal_outcome(chunks)
    assert facts.finish_reason == "tool_calls"
    assert facts.outcome == "success_tool_only"
    assert facts.useful_output_seen is True
    assert facts.tool_call_count == 1
    invalid = classify_turn_terminal_outcome([{"choices": [{
        "delta": {"tool_calls": [{"index": 0, "function": {
            "name": "", "arguments": "{}",
        }}]}, "finish_reason": "tool_calls",
    }]}])
    assert invalid.useful_output_seen is False and invalid.replay_safe is False
    facts = classify_turn_terminal_outcome([{
        "choices": [{"delta": {"reasoning_content": "r"}, "finish_reason": "length"}],
        "usage": {"completion_tokens": 10},
    }])
    assert facts.completion_tokens == 10 and facts.reasoning_tokens is None
    assert facts.outcome != "reasoning_budget_exhausted"
    prepared = prepare_multimodal_compaction_request(
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]},
        alias="compaction-resilient", strip_images=True,
    )
    assert prepared.payload["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": OMITTED_IMAGE_PLACEHOLDER}]},
    ]


def test_admission_explicit_image_support_null_budget_and_local_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "0")
    monkeypatch.setenv("BRIDGE_COMPACTION_OUTPUT_DEFAULT", "65536")
    monkeypatch.setenv("BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", "65536")
    image_request: dict[str, object] = {
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}],
    }
    for supports, status, expected in (
        (False, "supported", "image_unsupported"), (True, "disabled", None),
    ):
        _, err, _ = evaluate_route_budget_and_modality(image_request, {
            "context_window": 100_000, "supports_images": supports,
            "images": {"status": status},
        })
        assert err == expected
    # F-003: an explicit `max_tokens: null` is not a client-provided limit; it
    # must not defeat compaction's budget-injection suppression.
    out, err, _ = evaluate_route_budget_and_modality(
        {"model": "compaction-resilient", "max_tokens": None,
         "messages": [{"role": "user", "content": "hi"}]},
        {"context_window": 100_000, "max_tokens": 65_536},
        alias="compaction-resilient", is_compaction=True,
    )
    assert err is None and "max_tokens" not in out
    chain = FallbackChain(
        candidates=(FallbackCandidate("small", "subscription", 10),),
        declared_context_window=10, disabled_target="small",
        preserve_alias_in_response=True, exhausted_status_code=429,
    )
    prep = PreparedAliasRequest({}, 0, 0, 0, 50, "structural", None)
    assert collect_local_rejections(chain, prep, {"other"}, set()) == [
        {"candidate": "small", "reason": "context_window_exceeded", "local": True},
    ]


def test_terminal_usage_alias_and_usage_log_event_id_precedence() -> None:
    choice: dict[str, object] = {
        "delta": {"reasoning_content": "r"}, "finish_reason": "length",
    }
    facts = _classify(choice, {"completion_tokens": 10})
    assert facts.completion_tokens == 10 and facts.reasoning_tokens is None
    assert facts.outcome != "reasoning_budget_exhausted"
    usage = {"output_tokens": 10, "reasoning_tokens": 10}
    facts = _classify(choice, usage)
    assert facts.completion_tokens == facts.reasoning_tokens == 10
    assert facts.outcome == "reasoning_budget_exhausted"
    assert _classify({**choice, "finish_reason": "stop"}, usage).outcome != (
        "reasoning_budget_exhausted"
    )
    assert _extract_event_key(b'{"event_id":"event","request_id":"request"}') == "event"
    assert _extract_event_key(b'{"event_id":"","request_id":"request"}') == "request"
    assert _extract_event_key(b'{"request_id":"request"}') == "request"
    assert _extract_event_key(b'{"event_id":"","request_id":""}') is None


def test_sse_metadata_forwarding_and_response_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[bytes] = []
    relay = _SseRelay(written.append, None, PassthroughLimits(), {})
    raw = b'data: {"id":"metadata-only"}\n\n'
    assert relay._handle_chunk(raw, {"id": "metadata-only"}) is False
    assert written == [raw]
    assert relay.outcome.committed is True
    assert relay.outcome.done is False
    publish = Mock()
    monkeypatch.setattr("adapters.passthrough_adapter.terminal_policy.publish_body", publish)
    adapter = object.__new__(PassthroughAdapter)
    for status in (200, 201, 502):
        publish.reset_mock()
        response = Mock(spec=HTTPResponse, status=status)
        response.configure_mock(**{"getheaders.return_value": []})
        start, write, handler = Mock(), Mock(), object()
        sink = Mock(spec=ResponseSink, start=start, write=write, _handler=handler)
        assert adapter._emit_response(response, sink, (b"{}", False)) is True
        start.assert_called_once_with(status, [("Content-Length", "2")])
        write.assert_called_once_with(b"{}")
        if status == 200:
            publish.assert_called_once_with(handler, b"{}")
        else:
            publish.assert_not_called()


def test_route_headroom_structural_provenance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "0")
    monkeypatch.setenv("BRIDGE_MULTIMODAL_CHARS_PER_TOKEN", "3")
    monkeypatch.setenv("BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", "65536")
    request: dict[str, object] = {
        "model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "a" * 3000}],
    }
    model = {"context_window": 2000, "max_tokens": 1800, "output_budget_injection": True}
    out, err, _ = evaluate_route_budget_and_modality(
        request, model, enforce_headroom=True, is_compaction=False,
    )
    limit = out["max_tokens"]
    assert err is None and isinstance(limit, int) and 0 < limit < 1500
    unknown, err, _ = evaluate_route_budget_and_modality(
        request, model, enforce_headroom=False, is_compaction=False,
    )
    assert err is None and unknown["max_tokens"] == 1800
    compact, err, _ = evaluate_route_budget_and_modality(
        request, model, enforce_headroom=True, is_compaction=True,
    )
    assert err is None and "max_tokens" not in compact


async def test_dispatch_headers_and_alias_without_default_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "0")
    chain = FallbackChain(
        candidates=(FallbackCandidate("m1", "subscription", 10000),),
        declared_context_window=10000, disabled_target="m1",
        preserve_alias_in_response=True, exhausted_status_code=429, default_output_tokens=None,
    )
    request: dict[str, object] = {
        "model": "a", "messages": [{"role": "user", "content": "hi"}],
    }
    assert "max_tokens" not in prepare_alias_request(request, "a", chain).payload
    explicit = prepare_alias_request({**request, "max_tokens": 100}, "a", chain)
    assert explicit.effective_output_limit == 100
    catalog = FallbackCatalog(
        chains=MappingProxyType({"a": chain}), quota_rules=MappingProxyType({}),
        max_hops=1, total_budget_s=10.0, attempt_first_byte_timeout_s=5.0,
        chars_per_token=3.0, allow_paid=False,
    )
    upstream = DispatchResponse(status_code=200, headers={
        "X-Custom": "keep", "X-Bridge-Fallback-Model": "stale",
        "X-Bridge-Fallback-Attempts": "99",
    })
    ports = DispatchPorts(
        send=AsyncMock(return_value=upstream),
        breaker=Mock(is_blocked=Mock(return_value=False)), record_start_failure=Mock(),
    )
    resp = await FallbackDispatcher(
        catalog, ports, {"BRIDGE_MODEL_FALLBACK_ENABLED": "true"},
    ).dispatch(request)
    assert resp.status_code == 200
    assert dict(resp.headers) == {
        "X-Custom": "keep", "x-bridge-fallback-model": "m1",
        "x-bridge-fallback-attempts": "1",
    }
