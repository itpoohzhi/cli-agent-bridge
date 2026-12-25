"""Targeted regressions for the unanimous Council `p01` (`bridge-1`) `r1` blockers."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import final

import pytest

from adapters.passthrough_terminal_policy import (
    TerminalCapture,
    _classify,
    _publish,
    observe_stream,
    publish_body,
    stream_facts,
)
from core.fallback_admission import (
    _should_inject_budget,
    evaluate_route_budget_and_modality,
)
from core.request_retry_scope import semantic_frame
from core.turn_terminal_facts import TurnTerminalFacts


@final
@dataclass
class _Outcome:
    finish_reason: str | None = None
    terminal_outcome: str | None = None
    useful_output_seen: bool = False
    last_chunk: dict[str, object] | None = None
    last_usage: dict[str, object] | None = None
    tool_calls_published: int = 0
    terminal_capture: TerminalCapture = field(default_factory=TerminalCapture)


def test_classify_reasoning_already_committed_forbids_replay() -> None:
    """F-002: reasoning_content already streamed to the client forbids replay."""
    choice = {"delta": {"reasoning_content": "thinking"}, "finish_reason": "length"}
    facts = _classify(
        choice,
        {"completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 10}},
    )
    assert facts.outcome == "reasoning_budget_exhausted"
    assert facts.replay_safe is False


def test_observe_stream_content_seen_rejects_whitespace_and_non_text_shapes() -> None:
    """F-002/F-005: whitespace-only or non-text content never sets content_seen."""
    out = _Outcome()
    observe_stream(out, {"choices": [{"delta": {"content": "   "}}]})
    assert out.terminal_capture.content_seen is False
    observe_stream(out, {"choices": [{"delta": {"content": {"invalid": True}}}]})
    assert out.terminal_capture.content_seen is False
    observe_stream(out, {"choices": [{"delta": {"content": [{"text": "  "}]}}]})
    assert out.terminal_capture.content_seen is False
    observe_stream(out, {"choices": [{"delta": {"content": [{"text": "hi"}]}}]})
    assert out.terminal_capture.content_seen is True


def test_stream_facts_unconfirmed_tool_publication_is_fail_closed() -> None:
    """F-001: tool_calls_published alone is not structural proof of validity."""
    out = _Outcome(
        finish_reason="tool_calls",
        tool_calls_published=1,
        terminal_capture=TerminalCapture(tools_seen=True, valid_tool_count=0),
    )
    facts = stream_facts(out)
    assert facts.useful_output_seen is False
    assert facts.replay_safe is False


def test_observe_stream_content_filter_is_not_masked_by_sibling_stop() -> None:
    """F-001: content_filter on one choice index must survive a sibling stop."""
    out = _Outcome()
    observe_stream(
        out,
        {
            "choices": [
                {"index": 0, "finish_reason": "content_filter"},
                {"index": 1, "finish_reason": "stop"},
            ]
        },
    )
    assert out.finish_reason == "content_filter"


def test_compaction_null_max_tokens_does_not_inject_output_budget() -> None:
    """F-003: an explicit `max_tokens: null` must not count as a client limit."""
    out, err, _msg = evaluate_route_budget_and_modality(
        {
            "model": "compaction-resilient",
            "max_tokens": None,
            "messages": [{"role": "user", "content": "hi"}],
        },
        {"context_window": 100_000, "max_tokens": 65_536},
        alias="compaction-resilient",
        is_compaction=True,
    )
    assert err is None
    assert "max_tokens" not in out and "max_completion_tokens" not in out


@final
class _RaisingHandler:
    def _telemetry_usage(self, usage: object) -> None:
        _ = usage
        raise RuntimeError("usage hook boom")

    def _telemetry_meta(self, **_kw: object) -> None:
        raise RuntimeError("meta hook boom")


def test_publish_hook_failure_does_not_raise_and_logs_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F-005/F-007: a failing telemetry hook must not fail the response, but must log."""
    caplog.set_level(logging.DEBUG, logger="adapters.passthrough_terminal_policy")
    facts = TurnTerminalFacts(
        outcome="success",
        useful_output_seen=True,
        replay_safe=False,
        slot_penalty=False,
        finish_reason="stop",
        reasoning_tokens=None,
        completion_tokens=1,
        tool_call_count=0,
    )
    _publish(_RaisingHandler(), facts, {"completion_tokens": 1})
    messages = [record.message for record in caplog.records]
    assert sum("passthrough telemetry hook failed" in m for m in messages) == 2


def test_publish_body_deeply_nested_json_recursion_error_is_safe() -> None:
    """F-006: a RecursionError from json.loads must not escape publish_body."""
    depth = 60_000
    body = ("[" * depth + "]" * depth).encode()
    assert publish_body(object(), body) is None


def test_publish_body_multi_choice_content_filter_is_not_masked() -> None:
    """F-019: content_filter on a later choice must survive choices[0] stop."""
    body = (
        b'{"choices":[{"index":0,"message":{"content":"ok"},"finish_reason":"stop"},'
        b'{"index":1,"message":{"content":""},"finish_reason":"content_filter"}]}'
    )
    facts = publish_body(object(), body)
    assert facts is not None
    assert facts.finish_reason == "content_filter"
    assert facts.useful_output_seen is False


def _tool_chunk(index: int, **function: str) -> dict[str, object]:
    call: dict[str, object] = {"index": index, "id": f"c{index}", "function": function}
    return {"choices": [{"delta": {"tool_calls": [call]}}]}


def test_stream_valid_call_plus_truncated_sibling_is_fail_closed() -> None:
    """F-020a: valid index=0 must not vouch for an incomplete index=1."""
    out = _Outcome(finish_reason="tool_calls", tool_calls_published=2)
    observe_stream(out, _tool_chunk(0, name="a", arguments="{}"), native_tools=True)
    observe_stream(out, _tool_chunk(1, name="b", arguments='{"x":'), native_tools=True)
    facts = stream_facts(out)
    assert facts.useful_output_seen is False
    assert facts.replay_safe is False


def test_stream_incremental_arguments_for_one_index_are_valid() -> None:
    """F-020b: argument fragments of one index are stitched before validation."""
    out = _Outcome(finish_reason="tool_calls", tool_calls_published=1)
    observe_stream(out, _tool_chunk(0, name="f", arguments='{"a":'), native_tools=True)
    observe_stream(out, _tool_chunk(0, arguments="1}"), native_tools=True)
    assert stream_facts(out).useful_output_seen is True


def test_m0067_stream_facts_published_or_tools_seen_fail_closed() -> None:
    """M0067: either tools_seen or tool_calls_published alone fails closed."""
    baseline = stream_facts(
        _Outcome(
            tool_calls_published=0,
            terminal_capture=TerminalCapture(tools_seen=False),
        )
    )
    assert baseline.outcome == "unknown_abort"
    out1 = _Outcome(
        tool_calls_published=1, terminal_capture=TerminalCapture(tools_seen=False)
    )
    out2 = _Outcome(
        tool_calls_published=0, terminal_capture=TerminalCapture(tools_seen=True)
    )
    for out in (out1, out2):
        facts = stream_facts(out)
        assert facts.useful_output_seen is False
        assert facts.replay_safe is False
        assert facts.outcome == "partial_tool_abort"
        assert facts.outcome != baseline.outcome


def test_m0039_unnamed_tool_call_with_valid_json_fails_closed() -> None:
    """M0039: a nameless call is invalid even when its arguments are valid JSON."""
    out = _Outcome(finish_reason="tool_calls", tool_calls_published=1)
    observe_stream(out, _tool_chunk(0, name="", arguments="{}"), native_tools=True)
    facts = stream_facts(out)
    assert facts.useful_output_seen is False
    assert facts.replay_safe is False
    assert facts.outcome == "partial_tool_abort"


def test_m0107_and_m0525_guards() -> None:
    """M0107/M0525: budget has_key bypass and semantic_frame payload guards."""
    assert (
        _should_inject_budget({"model": "other"}, {}, {"is_compaction": True}, True)
        is True
    )
    assert (
        _should_inject_budget({"model": "other"}, {}, {"is_compaction": True}, False)
        is False
    )
    assert semantic_frame(b'data: {"choices": [], "unexpected_key": 1}\n\n') is True
    assert semantic_frame(b'data: {"choices": "not-a-list"}\n\n') is True
    assert semantic_frame(b'data: {"choices": []}\n\n') is False
