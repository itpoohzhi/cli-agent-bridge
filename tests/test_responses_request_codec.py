"""Контракт чистой трансляции Chat-запросов в Responses."""

from __future__ import annotations

import copy
import json

import pytest

from core.responses_request_codec import ResponsesRequestError, encode_responses_request


def test_messages_and_images() -> None:
    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "rules"},
            {"role": "developer", "content": [{"type": "text", "text": "more"}]},
            {"role": "user", "content": "hello"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,eA==",
                            "detail": "low",
                        },
                    },
                ],
            },
        ],
    }
    original = copy.deepcopy(body)
    result = encode_responses_request(body)
    assert result == {
        "model": "m",
        "store": False,
        "stream": False,
        "instructions": "rules\n\nmore",
        "input": [
            {"role": "user", "content": "hello"},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "look"},
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,eA==",
                        "detail": "low",
                    },
                ],
            },
        ],
    }
    assert body == original


def test_parallel_tool_history() -> None:
    result = encode_responses_request(
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": "calling",
                    "tool_calls": [
                        {
                            "id": "a",
                            "function": {"name": "first", "arguments": {"x": 1}},
                        },
                        {"function": {"name": "second", "arguments": "{}"}},
                    ],
                },
                {"role": "tool", "tool_call_id": "a", "content": None},
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "content": [{"type": "text", "text": "yes"}],
                },
                {"role": "tool", "tool_call_id": "c", "content": {"ok": True}},
            ]
        }
    )
    assert result["input"][0] == {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "calling"}],
    }
    assert result["input"][1] == {
        "type": "function_call",
        "call_id": "a",
        "name": "first",
        "arguments": '{"x": 1}',
    }
    assert result["input"][2]["call_id"] == "call_1"
    assert [item["output"] for item in result["input"][3:]] == [
        "",
        "yes",
        json.dumps({"ok": True}),
    ]


@pytest.mark.parametrize(
    "choice",
    [
        "auto",
        "none",
        "required",
        {"type": "function", "function": {"name": "f"}},
        {"type": "function", "name": "f"},
    ],
)
def test_tools_and_controls(choice: object) -> None:
    function = {"name": "f", "parameters": {"type": "object"}, "strict": True}
    result = encode_responses_request(
        {
            "messages": [],
            "tools": [
                {"type": "function", "function": function},
                {"type": "function", **function},
            ],
            "tool_choice": choice,
            "max_tokens": 9,
            "max_completion_tokens": 11,
            "parallel_tool_calls": False,
            "temperature": 0,
            "top_p": 0.9,
            "prompt_cache_key": "key",
            "user": "u",
            "stream_options": {"include_usage": True},
            "n": 2,
            "frequency_penalty": 0,
            "presence_penalty": 1,
            "logprobs": True,
            "top_logprobs": 2,
        },
        force_stream=True,
    )
    assert result["tools"] == [{"type": "function", **function}] * 2
    assert result["tool_choice"] == (
        choice if isinstance(choice, str) else {"type": "function", "name": "f"}
    )
    assert result["max_output_tokens"] == 11
    assert result["store"] is False and result["stream"] is True
    assert result["parallel_tool_calls"] is False and result["temperature"] == 0
    assert (
        result["top_p"] == 0.9
        and result["prompt_cache_key"] == "key"
        and result["user"] == "u"
    )
    assert not set(result) & {
        "messages",
        "stream_options",
        "n",
        "max_tokens",
        "max_completion_tokens",
        "frequency_penalty",
        "presence_penalty",
        "logprobs",
        "top_logprobs",
    }


@pytest.mark.parametrize(
    "effort", ["low", "high", "max", " HIGH ", "off", "none", "disabled", "", None]
)
def test_reasoning(effort: str | None) -> None:
    body = {
        "messages": [],
        "reasoning_effort": effort,
        "reasoning": {"summary": "auto"},
    }
    original = copy.deepcopy(body)
    result = encode_responses_request(body)
    if effort and effort.strip().lower() not in {"off", "none", "disabled"}:
        assert result["reasoning"] == {
            "effort": effort.strip().lower(),
            "summary": "auto",
        }
    else:
        assert "reasoning" not in result
    assert "reasoning_effort" not in result and body == original


def test_formats_and_fallbacks() -> None:
    assert encode_responses_request({"messages": [], "effort": "low", "max_tokens": 7})[
        "reasoning"
    ] == {"effort": "low"}
    assert (
        encode_responses_request({"messages": [], "max_tokens": 7})["max_output_tokens"]
        == 7
    )
    forms: list[dict] = [
        {"type": "json_object"},
        {
            "type": "json_schema",
            "json_schema": {"name": "f", "schema": {"type": "object"}, "strict": True},
        },
    ]
    for form in forms:
        result = encode_responses_request({"messages": [], "response_format": form})
        assert result["text"]["format"] == {
            "type": form["type"],
            **form.get("json_schema", {}),
        }


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"messages": "bad"},
        {"messages": [None]},
        {"messages": [{"role": "unknown"}]},
        {"messages": [{"role": "user", "content": [{"type": "audio"}]}]},
        {"messages": [], "tools": [None]},
    ],
)
def test_invalid_input(body: dict) -> None:
    with pytest.raises(ResponsesRequestError) as caught:
        encode_responses_request(body)
    assert caught.value.status == 400
