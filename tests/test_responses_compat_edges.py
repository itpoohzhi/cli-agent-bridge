"""Граничные сценарии интеграции Responses: инструменты, обрывы, ошибки."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.test_passthrough_responses_compat import (
    _Response,
    _call,
    transport as transport,
)
from tests.test_responses_sse_transcoder import USAGE, wire


@pytest.mark.parametrize("stream", [False, True])
def test_real_two_turn_shape_and_stable_affinity(transport, stream: bool) -> None:
    adapter, pending, sent = transport
    call = {
        "type": "function_call",
        "id": "item_a",
        "call_id": "a",
        "name": "f",
        "arguments": "{}",
    }
    body: dict[str, Any] = {
        "model": "m",
        "stream": stream,
        "messages": [{"role": "user", "content": "calculate"}],
        "tools": [
            {
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}},
            }
        ],
    }
    pending.append(
        _Response(
            wire(
                [
                    {
                        "type": "response.output_item.added",
                        "output_index": 1,
                        "item": call,
                    },
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": "item_a",
                        "delta": "{}",
                    },
                    {
                        "type": "response.output_item.done",
                        "output_index": 1,
                        "item": call,
                    },
                    {"type": "response.completed", "response": {"usage": USAGE}},
                ]
            )
        )
    )
    sink = _call(adapter, body)
    assert sink.status == 200
    if stream:
        chunks = [
            json.loads(line[6:])
            for line in sink.body.splitlines()
            if line.startswith(b"data: {")
        ]
        tool = next(
            c["choices"][0]["delta"]["tool_calls"][0]
            for c in chunks
            if c.get("choices", [{}])[0].get("delta", {}).get("tool_calls")
        )
        assert tool["function"] == {"name": "f", "arguments": "{}"}
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    else:
        result = json.loads(sink.body)
        assert result["choices"][0]["finish_reason"] == "tool_calls"
        assert (
            result["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
            == "{}"
        )
    first_session = sent[-1][2]["x-opencode-session"]
    body["messages"].extend(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "a",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "a", "content": "42"},
        ]
    )
    pending.append(
        _Response(
            wire(
                [
                    {"type": "response.output_text.delta", "delta": "42"},
                    {"type": "response.completed", "response": {"usage": USAGE}},
                ]
            )
        )
    )
    assert _call(adapter, body).status == 200
    assert sent[-1][2]["x-opencode-session"] == first_session
    assert sent[-1][1]["input"][-2:] == [
        {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a", "output": "42"},
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("terminal", [None, "response.failed", "error"])
def test_incomplete_and_error_reach_existing_guards(
    transport, stream: bool, terminal: str | None
) -> None:
    adapter, pending, _ = transport
    events = [{"type": "response.output_text.delta", "delta": "partial"}]
    if terminal:
        events.append(
            {
                "type": terminal,
                "error": {"message": "denied", "code": "provider_failed"},
            }
        )
    pending.append(_Response(wire(events)))
    sink = _call(adapter, {"model": "m", "stream": stream, "messages": []})
    expected = (
        (b"provider_failed" if stream else b"upstream_stream_error")
        if terminal
        else b"upstream_incomplete_stream"
    )
    assert expected in sink.body
    if stream:
        assert sink.status == 200 and sink.body.count(b"data: [DONE]") == 1
    else:
        assert sink.status == 502


def test_invalid_json_becomes_controlled_upstream_error(
    transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pending, _ = transport
    monkeypatch.setenv("BRIDGE_NONSTREAM_VIA_STREAM_ENABLED", "0")
    pending.append(_Response(b"not json", sse=False))
    sink = _call(adapter, {"messages": []})
    assert sink.status == 502 and b"upstream_invalid_response" in sink.body


@pytest.mark.parametrize("stream", [False, True])
def test_sse_tool_choice_none_uses_existing_policy(transport, stream: bool) -> None:
    adapter, pending, _ = transport
    call = {
        "type": "function_call",
        "id": "item_a",
        "call_id": "a",
        "name": "f",
        "arguments": "{}",
    }
    pending.append(
        _Response(
            wire(
                [
                    {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": call,
                    },
                    {
                        "type": "response.output_item.done",
                        "output_index": 0,
                        "item": call,
                    },
                    {"type": "response.completed", "response": {"usage": USAGE}},
                ]
            )
        )
    )
    sink = _call(adapter, {"messages": [], "stream": stream, "tool_choice": "none"})
    assert b"upstream_tool_mode_violation" in sink.body
    assert b'"tool_calls": [' not in sink.body
    assert sink.status == (200 if stream else 502)
