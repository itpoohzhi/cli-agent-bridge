"""Wave 1 Council regressions: admission and transport terminal facts."""

from __future__ import annotations
# pyright: reportPrivateUsage=false
from dataclasses import replace
import json
from unittest.mock import AsyncMock, Mock

import pytest
from adapters.passthrough_adapter import StreamOutcome
from adapters import passthrough_terminal_policy as tp
from core import model_fallback_chain as mfc
from core import fallback_chain_overrides as ov
from core import fallback_http_hook as hook
from core.quota_fallback_dispatch import DispatchPorts, FallbackDispatcher


def _chain() -> mfc.FallbackChain:
    return mfc.FallbackChain(
        candidates=(mfc.FallbackCandidate("m", "subscription", 100_000),),
        declared_context_window=100_000, disabled_target="m",
        preserve_alias_in_response=True, exhausted_status_code=429,
        default_output_tokens=8192,
    )


def test_null_limit_and_lazy_status() -> None:
    assert mfc._output_tokens(_chain(), {"max_tokens": None, "max_completion_tokens": 8192}) == 8192
    raw = {
        "candidates": [{"model": m, "cost_class": "subscription", "context_window": 100_000} for m in ("a", "b")],
        "declared_context_window": 100_000, "exhausted_status_code": 503,
    }
    assert mfc._chain(raw, {"BRIDGE_FALLBACK_EXHAUSTED_STATUS": "broken"}).exhausted_status_code == 503
    assert ov._field_and_key({"max_tokens": None}) == ("max_tokens", False)
    assert ov._field_and_key({"extra_body": {"max_completion_tokens": 8192}}) == ("max_completion_tokens", True)


def test_margin_and_mixed_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "65536")
    ch = replace(_chain(), candidates=(mfc.FallbackCandidate("m", "subscription", 1000),))
    prep = ov.prepare_alias_request({"messages": [], "max_tokens": 10}, "a", ch)
    assert prep.budget_error_code == "context_budget_exhausted"
    status, count, _ = ov.build_exhausted_result("a", [("a", "429_quota"), ("b", "http_500")], [])
    assert (status, count) == (503, 2)


def test_multichoice_blocks_and_malformed_calls() -> None:
    call = {"index": 0, "function": {"name": "f", "arguments": "{}"}}
    out = StreamOutcome()
    choices = [{"index": i, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"} for i in (0, 1)]
    tp.observe_stream(out, {"choices": choices}, native_tools=True)
    assert len(out.terminal_capture.tool_calls_by_index) == 2
    assert tp.stream_facts(out).useful_output_seen
    tp.observe_stream(out, {"choices": [{"delta": {"tool_calls": [None]}}]}, native_tools=True)
    assert not tp.stream_facts(out).useful_output_seen
    body = {"choices": [{"message": {"tool_calls": [call, None]}, "finish_reason": "tool_calls"}]}
    facts = tp.publish_body(object(), json.dumps(body).encode())
    assert facts is not None and not facts.useful_output_seen
    body = {"choices": [{"message": {"content": [{"type": "text", "text": "ok"}]}, "finish_reason": "stop"}]}
    facts = tp.publish_body(object(), json.dumps(body).encode())
    assert facts is not None and facts.useful_output_seen


def test_transport_error_overrides_success() -> None:
    out = StreamOutcome(finish_reason="stop", error_emitted=True)
    tp.observe_stream(out, {"choices": [{"delta": {"content": "partial"}}]})
    facts = tp.stream_facts(out)
    assert facts.outcome == "partial_content_abort"
    assert not facts.useful_output_seen and not facts.replay_safe


def test_declarative_image_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    cat = replace(mfc.empty_catalog(), chains={"plain": replace(_chain(), strip_images=True), "compaction": _chain()})
    monkeypatch.setattr(hook, "_catalog", lambda: cat)
    assert hook._strip_images("plain")
    assert not hook._strip_images("compaction")


async def test_disabled_fallback_budget_error_never_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "100000")
    send = AsyncMock()
    ports = DispatchPorts(send=send, breaker=Mock(), record_start_failure=Mock())
    cat = replace(mfc.empty_catalog(), chains={"a": _chain()})
    response = await FallbackDispatcher(cat, ports, env={}).dispatch({"model": "a", "messages": []})
    assert response.status_code == 503
    assert response.headers["x-bridge-fallback-attempts"] == "0"
    send.assert_not_awaited()
