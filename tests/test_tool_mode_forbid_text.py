"""RED tests for FORBID + ToollessTagPolicy.TEXT in response sanitizer."""

import json
from types import SimpleNamespace
from typing import Any

import pytest

from core.passthrough_response_text import (
    LiveParserError,
    NormalizerModeSpec,
    ToolMode,
    ToollessTagPolicy,
    sanitize_completion_body,
)


def _dummy_limits() -> SimpleNamespace:
    return SimpleNamespace(
        invoke_normalization_enabled=True,
        max_parallel_depth=1,
    )


def _completion_bytes(message: dict[str, Any]) -> bytes:
    payload = {
        "id": "chatcmpl-forbid-text",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "stop",
            }
        ],
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize(
    "prose",
    [
        'Example call: <tool_call>{"name":"foo"}</tool_call>',
        'Documentation mentions <invoke name="bar"> syntax.',
    ],
)
def test_forbid_text_preserves_prose_tags_without_502(prose: str) -> None:
    spec = NormalizerModeSpec(ToolMode.FORBID, ToollessTagPolicy.TEXT)
    body = _completion_bytes({"role": "assistant", "content": prose})

    result = sanitize_completion_body(body, None, _dummy_limits(), spec)
    parsed = json.loads(result.decode("utf-8"))
    message = parsed["choices"][0]["message"]

    assert message["content"] == prose
    assert "tool_calls" not in message


def test_forbid_text_still_rejects_native_structured_tool_calls() -> None:
    spec = NormalizerModeSpec(ToolMode.FORBID, ToollessTagPolicy.TEXT)
    body = _completion_bytes(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "foo", "arguments": "{}"},
                }
            ],
        }
    )

    with pytest.raises(LiveParserError, match="unexpected upstream tool calls"):
        sanitize_completion_body(body, None, _dummy_limits(), spec)


def test_forbid_reject_still_rejects_prose_tool_call_tag() -> None:
    spec = NormalizerModeSpec(ToolMode.FORBID, ToollessTagPolicy.ERROR)
    body = _completion_bytes(
        {
            "role": "assistant",
            "content": 'Bad prose <tool_call>{"name":"foo"}</tool_call>',
        }
    )

    with pytest.raises(LiveParserError):
        sanitize_completion_body(body, None, _dummy_limits(), spec)


def test_off_text_preserves_prose_tags_without_error() -> None:
    spec = NormalizerModeSpec(ToolMode.OFF, ToollessTagPolicy.TEXT)
    prose = 'Plain text <tool_call>{"name":"foo"}</tool_call>'
    body = _completion_bytes({"role": "assistant", "content": prose})

    result = sanitize_completion_body(body, None, _dummy_limits(), spec)
    parsed = json.loads(result.decode("utf-8"))

    assert parsed["choices"][0]["message"]["content"] == prose
    assert "tool_calls" not in parsed["choices"][0]["message"]
