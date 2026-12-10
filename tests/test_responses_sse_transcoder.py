"""Проверки SSE/JSON Responses против Chat-контракта."""

from __future__ import annotations

import io
import json

import pytest

from core.responses_sse_transcoder import (
    ResponsesSseLineReader,
    responses_json_to_chat_completion,
)
from core.usage_wire import extract_cache_read_tokens


def wire(events: list[dict]) -> bytes:
    return b"".join(
        (
            "event: "
            + event["type"]
            + "\r\ndata: "
            + json.dumps(event, ensure_ascii=False)
            + "\r\n\r\n"
        ).encode()
        for event in events
    )


def read_events(events: list[dict]) -> tuple[list[dict], bytes]:
    reader = ResponsesSseLineReader(
        io.BytesIO(wire(events)).readline, default_model="m"
    )
    lines = list(iter(reader.readline, b""))
    assert all(line.endswith(b"\n") for line in lines)
    raw = b"".join(lines)
    return [json.loads(line[6:]) for line in lines if line.startswith(b"data: {")], raw


USAGE = {
    "input_tokens": 361,
    "output_tokens": 30,
    "total_tokens": 391,
    "input_tokens_details": {"cached_tokens": 0},
    "output_tokens_details": {"reasoning_tokens": 11},
}
EXPECTED_USAGE = {
    "prompt_tokens": 361,
    "completion_tokens": 30,
    "total_tokens": 391,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 11},
}


def test_reasoning_text_usage_and_role() -> None:
    chunks, raw = read_events(
        [
            {
                "type": "response.created",
                "response": {"id": "resp_1", "created_at": 123, "model": "upstream"},
            },
            {"type": "response.reasoning_text.delta", "delta": "Думаю 😀"},
            {"type": "response.reasoning_summary_text.delta", "delta": "summary"},
            {"type": "response.output_text.delta", "delta": "answer"},
            {"type": "response.completed", "response": {"usage": USAGE}},
        ]
    )
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert [c["choices"][0]["delta"].get("reasoning_content") for c in chunks][1:3] == [
        "Думаю 😀",
        "summary",
    ]
    assert chunks[3]["choices"][0]["delta"]["content"] == "answer"
    assert all(
        c["id"] == "resp_1" and c["model"] == "upstream" and c["created"] == 123
        for c in chunks
    )
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"] == EXPECTED_USAGE
    assert raw.count(b"data: [DONE]\n\n") == 1


def test_parallel_calls_done_fallback_without_duplicates() -> None:
    first = {
        "type": "function_call",
        "id": "item_a",
        "call_id": "a",
        "name": "first",
        "arguments": '{"x":1}',
    }
    second = {
        "type": "function_call",
        "id": "item_b",
        "call_id": "b",
        "name": "second",
        "arguments": "{}",
    }
    chunks, _ = read_events(
        [
            {"type": "response.output_item.added", "output_index": 1, "item": first},
            {"type": "response.output_item.added", "output_index": 4, "item": second},
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "item_a",
                "output_index": 1,
                "delta": '{"x":',
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 1,
                "delta": "1}",
            },
            {"type": "response.output_item.done", "output_index": 1, "item": first},
            {"type": "response.output_item.done", "output_index": 4, "item": second},
            {"type": "response.completed", "response": {"output": [first, second]}},
        ]
    )
    calls = [
        call
        for chunk in chunks
        for call in chunk["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert [c["id"] for c in calls if "id" in c] == ["a", "b"]
    assert [
        "".join(c["function"].get("arguments", "") for c in calls if c["index"] == i)
        for i in (0, 1)
    ] == ['{"x":1}', "{}"]
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.parametrize(
    ("reason", "finish"),
    [
        ("max_output_tokens", "length"),
        ("content_filter", "content_filter"),
        ("other", "stop"),
    ],
)
def test_incomplete(reason: str, finish: str) -> None:
    chunks, raw = read_events(
        [
            {
                "type": "response.incomplete",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": reason},
                },
            }
        ]
    )
    assert chunks[-1]["choices"][0]["finish_reason"] == finish and b"[DONE]" in raw


@pytest.mark.parametrize("kind", ["response.failed", "error"])
def test_error(kind: str) -> None:
    error = {"message": "denied", "type": "permission_error", "code": "forbidden"}
    chunks, raw = read_events(
        [{"type": kind, "response": {"error": error}, "error": error}]
    )
    assert chunks[-1] == {"error": error} and b"[DONE]" in raw


def test_truncated_stream_does_not_invent_done() -> None:
    chunks, raw = read_events(
        [{"type": "response.output_text.delta", "delta": "partial"}]
    )
    assert chunks[-1]["choices"][0]["delta"]["content"] == "partial"
    assert b"[DONE]" not in raw


def test_json_parity_and_cache_usage() -> None:
    doc = {
        "id": "resp_1",
        "created_at": 123,
        "model": "m",
        "status": "completed",
        "usage": USAGE,
        "output": [
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "think"}],
            },
            {"type": "message", "content": [{"type": "output_text", "text": "answer"}]},
            {"type": "function_call", "call_id": "a", "name": "f", "arguments": "{}"},
        ],
    }
    result = responses_json_to_chat_completion(doc)
    assert (
        result["object"] == "chat.completion"
        and result["id"] == "resp_1"
        and result["created"] == 123
    )
    assert result["usage"] == EXPECTED_USAGE
    assert result["choices"] == [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "answer",
                "reasoning_content": "think",
                "tool_calls": [
                    {
                        "id": "a",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
        }
    ]
    assert extract_cache_read_tokens(USAGE) == 0
    assert (
        extract_cache_read_tokens(
            {**USAGE, "prompt_tokens_details": {"cached_tokens": 7}}
        )
        == 7
    )
