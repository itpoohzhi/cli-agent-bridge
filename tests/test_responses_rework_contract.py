"""Регрессии Совета: неверные ответы и сохранение семантики параметров."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import pytest

from core.responses_output_codec import responses_json_to_chat_completion
from core.responses_request_codec import ResponsesRequestError, encode_responses_request
from core.responses_sse_transcoder import ResponsesSseLineReader, ResponsesSseTranscoder


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "failed", "error": {"message": "boom"}},
        {"status": "error", "error": {"message": "boom"}},
        {"status": "completed", "error": {"message": "boom"}},
        {"error": "boom"},
        {"status": "failed"},
        {"status": "error"},
    ],
)
def test_failed_json_never_becomes_stop(fields: dict) -> None:
    with pytest.raises(ValueError, match="boom|response failed"):
        responses_json_to_chat_completion({**fields, "output": []})


MALFORMED_EVENTS = [
    {"type": "response.completed", "response": {"output": "x"}},
    {"type": "response.created", "response": "x"},
    {"type": "response.completed", "response": {"output": 1}},
    {"type": "response.completed", "response": {"output": [1]}},
    {"type": "response.output_item.added", "item": "x"},
    {"type": "response.output_item.done", "item": {"content": "x"}},
    {"type": "response.output_item.done", "item": {"content": [None]}},
    {"type": "response.completed", "response": {"output": [{"summary": 1}]}},
    {"type": "response.incomplete", "response": {"incomplete_details": "x"}},
    [],
    None,
]


@pytest.mark.parametrize("event", MALFORMED_EVENTS)
def test_malformed_event_is_terminal_error(event: Any) -> None:
    transcoder = ResponsesSseTranscoder()
    kind = event["type"] if isinstance(event, Mapping) else "response.completed"
    lines = transcoder.transcode(kind, event)
    error = json.loads(lines[0][6:])["error"]
    assert error["message"]
    assert error["type"] == "server_error"
    assert error["code"] == "upstream_invalid_response"
    assert lines[1:] == [b"\n", b"data: [DONE]\n", b"\n"]
    assert transcoder.transcode("response.completed", {}) == []
    assert transcoder.transcode("response.created", {"response": "x"}) == []


def test_invalid_utf8_event_name_is_replaced() -> None:
    raw = io.BytesIO(b"event: \xff\n\ndata: {}\n\n")
    reader = ResponsesSseLineReader(raw.readline)
    assert b"".join(iter(reader.readline, b""))


@pytest.mark.parametrize(
    ("output", "expected_reasoning"),
    [
        (None, None),
        ([{"type": "message", "content": None}], None),
        ([{"type": "reasoning", "summary": [], "content": None}], None),
        ([{"type": "reasoning", "summary": None, "content": []}], None),
        ([{"type": "reasoning", "summary": [{"text": "why"}], "content": None}], "why"),
        ([{"type": "reasoning", "summary": None, "content": [{"text": "why"}]}], "why"),
    ],
)
def test_nullable_output_containers(output: Any, expected_reasoning: str | None) -> None:
    result = responses_json_to_chat_completion({"status": "completed", "output": output})
    choice = result["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"] == ""
    assert choice["message"].get("reasoning_content") == expected_reasoning


@pytest.mark.parametrize("response", [None, {"output": None}])
def test_nullable_event_containers_do_not_interrupt_stream(response: Any) -> None:
    transcoder = ResponsesSseTranscoder()
    events = [
        {"type": "response.created", "response": response},
        {"type": "response.output_item.added", "item": None},
        {"type": "response.output_text.delta", "delta": "yes"},
        {"type": "response.output_item.done", "item": None},
        {"type": "response.completed", "response": response},
    ]
    lines = [
        line
        for event in events
        for line in transcoder.transcode(event["type"], {**event, "response": response})
    ]
    chunks = [json.loads(line[6:]) for line in lines if line.startswith(b"data: {")]
    assert all("error" not in chunk for chunk in chunks)
    assert chunks[1]["choices"][0]["delta"]["content"] == "yes"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert lines.count(b"data: [DONE]\n") == 1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("n", 2),
        ("n", True),
        ("n", False),
        ("stop", "END"),
        ("stop", ["END"]),
        ("stop", ("END",)),
        ("logprobs", True),
        ("top_logprobs", 0),
        ("top_logprobs", 2),
        ("presence_penalty", 0.5),
        ("frequency_penalty", -0.5),
        ("logit_bias", {"1": 1}),
        ("seed", 42),
        ("seed", 0),
    ],
)
def test_unrepresentable_controls_fail_closed(key: str, value: Any) -> None:
    with pytest.raises(ResponsesRequestError, match=key) as caught:
        encode_responses_request({"messages": [], key: value})
    assert caught.value.status == 400


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("n", 1),
        ("n", None),
        ("stop", None),
        ("stop", []),
        ("stop", ()),
        ("stop", ""),
        ("logprobs", False),
        ("logprobs", None),
        ("top_logprobs", None),
        ("presence_penalty", 0),
        ("presence_penalty", 0.0),
        ("frequency_penalty", 0),
        ("frequency_penalty", None),
        ("presence_penalty", None),
        ("logit_bias", None),
        ("logit_bias", {}),
        ("seed", None),
    ],
)
def test_neutral_controls_are_accepted(key: str, value: Any) -> None:
    assert encode_responses_request({"messages": [], key: value}) == {
        "store": False,
        "stream": False,
        "input": [],
    }


def test_native_controls_are_copied() -> None:
    metadata = {"owner": "test"}
    result = encode_responses_request(
        {"messages": [], "metadata": metadata, "service_tier": "auto"}
    )
    assert result["metadata"] == metadata and result["metadata"] is not metadata
    assert result["service_tier"] == "auto"


def test_invalid_native_control_types_are_not_forwarded() -> None:
    result = encode_responses_request(
        {"messages": [], "metadata": "x", "service_tier": 1}
    )
    assert "metadata" not in result and "service_tier" not in result


def test_metadata_mapping_is_json_serializable() -> None:
    result = encode_responses_request(
        {"messages": [], "metadata": MappingProxyType({"owner": "test"})}
    )
    assert json.loads(json.dumps(result))["metadata"] == {"owner": "test"}
