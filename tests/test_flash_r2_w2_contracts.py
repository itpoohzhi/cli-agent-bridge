"""Wave 2 regressions for delivery, terminal facts and request policies."""

import json
from unittest.mock import Mock, patch

import pytest

from core.multimodal_input_policy import (
    SANITIZED_IMAGE_URL,
    count_input_images,
    prepare_multimodal_compaction_request,
)
from core.output_budget_policy import resolve_output_budget
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope
from core.request_retry_sink import RequestAttemptSink
from core.turn_terminal_facts import classify_turn_terminal_outcome


def scope() -> RequestRetryScope:
    return RequestRetryScope(RequestRetryFlags(), "/v1", "model", "")


def frame(delta: dict[str, object]) -> bytes:
    return b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode() + b"\n\n"


@pytest.mark.parametrize("key", ["reasoning", "reasoning_content"])
def test_reasoning_delivered_immediately(key: str) -> None:
    inner = Mock()
    sink = RequestAttemptSink(inner, scope())
    sink.start(200, [("Content-Type", "text/event-stream")])
    data = frame({key: "thinking"})
    sink.write(data)
    inner.write.assert_called_once_with(data)
    assert sink.scope.content_committed


def test_pretty_json_is_observed() -> None:
    sink = RequestAttemptSink(Mock(), scope())
    sink.start(200, [("Content-Type", "application/json")])
    sink.write(json.dumps({"choices": [{"message": {"content": "ok"},
                                          "finish_reason": "stop"}]}, indent=2).encode())
    assert sink.scope.terminal_facts().outcome == "success"


@pytest.mark.parametrize("reason", ["stop", "function_call", "tool_calls", None])
@pytest.mark.parametrize("key", ["tool_calls", "function_call"])
def test_tool_only_terminal(reason: str | None, key: str) -> None:
    fn = {"name": "f", "arguments": "{}"}
    value = [{"function": fn}] if key == "tool_calls" else fn
    facts = classify_turn_terminal_outcome([
        {"choices": [{"delta": {key: value}, "finish_reason": reason}]}
    ])
    assert facts.outcome == ("partial_tool_abort" if reason is None else "success_tool_only")
    assert facts.replay_safe is False


def test_nullable_continuation_and_invalid_sibling() -> None:
    state = scope()
    state.observe(frame({"tool_calls": [{"function": {"name": "f", "arguments": "{"}}]}))
    state.observe(frame({"tool_calls": [{"function": {"name": None, "arguments": "}"}}]}))
    state.finish_reason = "tool_calls"
    assert state.terminal_facts().outcome == "success_tool_only"
    state.observe(frame({"tool_calls": [None]}))
    assert state.terminal_facts().outcome == "partial_tool_abort"


@pytest.mark.parametrize("arguments", ["null", "[]", "42", '"str"'])
def test_arguments_require_object(arguments: str) -> None:
    state = scope()
    state.observe(frame({"tool_calls": [{"function": {"name": "f", "arguments": arguments}}]}))
    state.finish_reason = "tool_calls"
    assert state.terminal_facts().outcome == "partial_tool_abort"


@pytest.mark.parametrize("text", ["data:image/png;base64,abc", SANITIZED_IMAGE_URL])
def test_image_like_text_is_preserved(text: str) -> None:
    payload = {"messages": [{"content": text}]}
    assert count_input_images(payload) == 0
    assert prepare_multimodal_compaction_request(payload, strip_images=True).payload == payload


@pytest.mark.parametrize("kind,expected", [("input_image", "input_text"), ("image_url", "text")])
def test_image_replacement_type(kind: str, expected: str) -> None:
    result = prepare_multimodal_compaction_request(
        {"messages": [{"role": "user", "content": [{"type": kind, "image_url": "data:image/png;base64,abc"}]}]}, strip_images=True
    )
    assert result.payload["messages"][0]["content"][0]["type"] == expected


def test_unknown_budget_cannot_exceed_context() -> None:
    result = resolve_output_budget({}, context_window=512)
    assert result.effective_output_limit == 512


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("nested", [False, True])
def test_bool_budget_is_invalid(field: str, nested: bool) -> None:
    payload: dict[str, object] = {field: True}
    if nested:
        payload = {"extra_body": payload}
    assert resolve_output_budget(payload).error_code == "invalid_output_limit"


@pytest.mark.parametrize("env,value", [
    ("BRIDGE_UNKNOWN_BOUND_OUTPUT_CAP", "-1"),
    ("BRIDGE_DEFAULT_SAFETY_MARGIN", "abc"),
])
def test_invalid_env_is_rejected(monkeypatch: pytest.MonkeyPatch, env: str, value: str) -> None:
    monkeypatch.setenv(env, value)
    with pytest.raises(ValueError):
        resolve_output_budget({})


@pytest.mark.parametrize("control", [{"unknown": True}, {"logprobs": {"x": 1}},
                                     {"finish_reason": "unknown"}])
def test_unknown_choice_is_conservative(control: dict[str, object]) -> None:
    state = scope()
    state.observe(b"data: " + json.dumps({"choices": [control]}).encode())
    assert state.content_committed


def test_tool_arguments_parse_only_at_terminal() -> None:
    state = scope()
    with patch("core.request_retry_scope.json.loads", wraps=json.loads) as loads:
        state._observe_tools([{"function": {"name": "f", "arguments": "{"}}])
        for _ in range(100):
            state._observe_tools([{"function": {"arguments": " "}}])
        state._observe_tools([{"function": {"arguments": "}"}}])
        assert loads.call_count == 0
        state.finish_reason = "tool_calls"
        assert state.terminal_facts().outcome == "success_tool_only"
        assert loads.call_count == 1


@pytest.mark.parametrize("reason", ["content_filter", "response_filter", None])
def test_unsafe_choice_overrides_success(reason: str | None) -> None:
    facts = classify_turn_terminal_outcome([{"choices": [
        {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"},
        {"index": 1, "delta": {"content": "partial"}, "finish_reason": reason},
    ]}])
    assert facts.outcome == (reason or "partial_content_abort")
    assert not facts.useful_output_seen
    assert not facts.replay_safe
