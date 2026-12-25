import json

import pytest

from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.turn_terminal_facts import classify_turn_terminal_outcome
from core.multimodal_input_policy import (
    count_input_images,
    prepare_multimodal_compaction_request,
)
from core.output_budget_policy import resolve_output_budget


def scope_for(chunk):
    scope = RequestRetryScope(RequestRetryFlags(), "/", "model", "")
    scope.observe(b"data: " + json.dumps(chunk).encode() + b"\n\n")
    return scope


@pytest.mark.parametrize(
    "field", ["content", "refusal", "reasoning", "reasoning_content"]
)
def test_normalized_parity(field):
    chunk = {
        "choices": [{"message": {field: "visible"}, "finish_reason": "stop"}],
        "usage": {
            "reasoning_tokens": 5,
            "completion_tokens_details": {"reasoning_tokens": 0},
        },
    }
    direct = classify_turn_terminal_outcome([chunk])
    observed = scope_for(chunk).terminal_facts()
    assert direct.outcome == observed.outcome
    assert direct.useful_output_seen == observed.useful_output_seen
    assert direct.reasoning_tokens == observed.reasoning_tokens == 5


@pytest.mark.parametrize(
    "comment", ["connected", "keep-alive", "heartbeat", "anything"]
)
def test_comments(comment):
    scope = RequestRetryScope(RequestRetryFlags(), "/", "", "")
    scope.observe((" \t: " + comment + "\n\n").encode())
    assert scope.replay_safe


def test_unknown_semantics():
    assert not scope_for({"choices": [], "extension": {"text": "answer"}}).replay_safe


@pytest.mark.parametrize("finish", [None, "length", "tool_calls", "stop"])
def test_parallel_tools(finish):
    calls = [
        {"function": {"name": name, "arguments": args}}
        for name, args in [("x", '{"x":1}'), ("y", '{"y":2}')]
    ]
    chunk = {
        "choices": [
            {"index": 0, "message": {"tool_calls": calls}, "finish_reason": finish}
        ]
    }
    for facts in (
        classify_turn_terminal_outcome([chunk]),
        scope_for(chunk).terminal_facts(),
    ):
        assert facts.tool_call_count == 2
        assert facts.outcome == (
            "success_tool_only"
            if finish in ("stop", "tool_calls")
            else "partial_tool_abort"
        )
        assert not facts.replay_safe


def test_choices_and_mixed_output():
    chunk = {
        "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"},
            {
                "index": 1,
                "delta": {
                    "refusal": "No",
                    "tool_calls": [{"index": 0, "function": {"arguments": "{"}}],
                },
                "finish_reason": "length",
            },
        ]
    }
    state = scope_for(chunk)
    facts = state.terminal_facts()
    assert facts.outcome == "partial_tool_abort"
    assert not facts.useful_output_seen
    assert not facts.replay_safe
    assert state.useful_output_seen
    assert classify_turn_terminal_outcome([chunk]) == facts


def test_schema_untouched():
    payload = {
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [
            {
                "function": {
                    "parameters": {"properties": {"image_url": {"type": "string"}}}
                }
            }
        ],
    }
    assert count_input_images(payload) == 0
    assert (
        prepare_multimodal_compaction_request(payload, strip_images=True).payload
        == payload
    )


@pytest.mark.parametrize("window", [32768, 65536])
@pytest.mark.parametrize("bound", [1, 100])
def test_default_headroom(window, bound):
    assert (
        resolve_output_budget(
            {}, context_window=window, input_upper_bound=bound, bound_provenance="exact"
        ).error_code
        is None
    )


def test_bounded_scan(monkeypatch):
    monkeypatch.setattr("core.turn_terminal_facts.MAX_TURN_TEXT_BYTES", 64)
    chunk = {"choices": [{"delta": {"content": "x" * 100}, "finish_reason": "stop"}]}
    facts = classify_turn_terminal_outcome([chunk])
    assert facts.outcome == "partial_content_abort"
    assert not facts.replay_safe


def test_choice_tool_indices_are_isolated():
    chunk = {
        "choices": [
            {
                "index": i,
                "delta": {
                    "tool_calls": [
                        {"index": 0, "function": {"name": "f", "arguments": args}}
                    ]
                },
                "finish_reason": "tool_calls",
            }
            for i, args in enumerate(['{"x":1}', '{"y":2}'])
        ]
    }
    for facts in (
        classify_turn_terminal_outcome([chunk]),
        scope_for(chunk).terminal_facts(),
    ):
        assert facts.outcome == "success_tool_only"
        assert facts.tool_call_count == 2


def test_stream_fragments_join_by_id():
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"id": "a", "function": fn}]},
                    "finish_reason": finish,
                }
            ]
        }
        for fn, finish in [
            ({"name": "f", "arguments": "{"}, None),
            ({"arguments": "}"}, "tool_calls"),
        ]
    ]
    scope = RequestRetryScope(RequestRetryFlags(), "/", "", "")
    for chunk in chunks:
        scope.observe(b"data: " + json.dumps(chunk).encode() + b"\n\n")
    assert (
        scope.terminal_facts().outcome
        == classify_turn_terminal_outcome(chunks).outcome
        == "success_tool_only"
    )
