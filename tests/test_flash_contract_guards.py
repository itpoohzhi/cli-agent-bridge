"""Micro-contract guards for fallback budget, tool delta merge, and retry sink flush."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import pytest

from typing import final

from core.fallback_chain_overrides import prepare_alias_request
from core.model_fallback_chain import FallbackCandidate, FallbackChain
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink
from core.turn_terminal_facts import _ToolCall, _merge_tool_call_delta


@final
class _StubSink:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        _ = status, headers

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_prepare_alias_null_max_tokens_with_no_chain_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_DEFAULT_SAFETY_MARGIN", "0")
    chain = FallbackChain(
        candidates=(FallbackCandidate("m1", "subscription", 10_000),),
        declared_context_window=10_000,
        disabled_target="m1",
        preserve_alias_in_response=True,
        exhausted_status_code=429,
        default_output_tokens=None,
    )
    req: dict[str, object] = {
        "model": "a",
        "max_tokens": None,
        "messages": [{"role": "user", "content": "hi"}],
    }
    prep = prepare_alias_request(req, "a", chain)
    assert "max_tokens" not in prep.payload
    assert prep.effective_output_limit is None


def test_merge_tool_call_delta_preserves_call_id_on_empty_delta() -> None:
    acc: dict[int, _ToolCall] = {}
    _merge_tool_call_delta(
        acc,
        {"index": 0, "id": "call-1", "function": {"name": "fn", "arguments": "{"}},
    )
    _merge_tool_call_delta(
        acc,
        {"index": 0, "id": "", "function": {"arguments": "}"}},
    )
    assert acc[0].call_id == "call-1"
    assert acc[0].name == "fn"
    assert acc[0].arguments == "{}"


def test_retry_sink_flush_text_only_does_not_mark_buffered_reasoning() -> None:
    inner = _StubSink()
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "")
    sink = RequestAttemptSink(inner, scope)
    sink.start(200, [("Content-Type", "text/event-stream")])
    sink.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
    sink.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
    assert scope.reasoning_seen is False
    assert scope.content_committed is True
    sink.pending.extend(b"data: [DONE]\n\n")
    sink._flush()
    facts = sink.scope.tracker.snapshot()
    assert facts.reasoning_bytes == 0
    assert facts.content_bytes > 0
    assert len(inner.writes) == 3
