from dataclasses import dataclass, field

import pytest

from adapters import passthrough_terminal_policy as tp
from core.fallback_chain_overrides import build_exhausted_result
from core.fallback_http_hook import _finalize_response
from core.quota_fallback_dispatch import DispatchResponse


@dataclass
class Outcome:
    terminal_capture: tp.TerminalCapture = field(default_factory=tp.TerminalCapture)
    finish_reason: str | None = "tool_calls"
    terminal_outcome: str | None = None
    useful_output_seen: bool = False
    last_chunk: dict[str, object] | None = None
    last_usage: dict[str, object] | None = None
    tool_calls_published: int = 0


def chunk(calls: object) -> dict[str, object]:
    return {"choices": [{"delta": {"tool_calls": calls}}]}


def test_blocked_without_quota_evidence() -> None:
    status, _, body = build_exhausted_result("a", [("m", "blocked")], [])
    assert status == 503
    assert body["error"]["type"] == "service_unavailable_error"


def test_partial_permanent_rejections_preserve_response() -> None:
    response = DispatchResponse(status_code=429, headers={"Retry-After": "9"})
    rows: list[dict[str, object]] = [{"candidate": "b", "reason": "image_unsupported"}]
    assert _finalize_response("a", response, rows, 0, {"a", "b"}) is response
    assert _finalize_response("a", response, rows, 0, {"b"}).status_code == 400


@pytest.mark.parametrize("calls", [
    "invalid", [{"function": "str"}], [{"function": {"name": 42}}],
    [{"function": {"arguments": 123}}],
])
def test_bad_tool_types_fail_closed(calls: object) -> None:
    out = Outcome()
    tp.observe_stream(out, chunk(calls), native_tools=True)
    assert out.terminal_capture.malformed_tools
    assert not tp.stream_facts(out).useful_output_seen


def test_storage_budgets_fail_closed() -> None:
    for state in (
        tp.TerminalCapture(max_tool_indices=1),
        tp.TerminalCapture(max_argument_bytes=1),
        tp.TerminalCapture(max_total_bytes=1),
        tp.TerminalCapture(max_fragments=1),
    ):
        out = Outcome(terminal_capture=state)
        for i in range(10):
            tp.observe_stream(out, chunk([{"index": i, "function": {"name": "f", "arguments": "{}"}}]), native_tools=True)
        assert state.malformed_tools
        assert len(state.tool_calls_by_index) <= 2
        assert not tp.stream_facts(out).useful_output_seen


def test_finish_index_budget() -> None:
    out = Outcome(terminal_capture=tp.TerminalCapture(max_finish_indices=1))
    for i in range(10):
        tp.observe_stream(out, {"choices": [{"index": i, "finish_reason": "stop"}]})
    assert len(out.terminal_capture.finish_reasons) == 1
    assert out.terminal_capture.malformed_tools


def test_usage_fallback_and_positive_retention() -> None:
    out = Outcome()
    tp.observe_stream(out, {"usage": {}, "choices": [{"usage": {"completion_tokens": 7}}]})
    tp.observe_stream(out, {"usage": {"completion_tokens": 0, "prompt_tokens": 3}})
    assert out.last_usage == {"completion_tokens": 7, "prompt_tokens": 3}


def test_sanitized_relay_tracks_complete_and_truncated_sibling() -> None:
    from adapters.passthrough_adapter import _SseRelay
    from adapters.passthrough_adapter import PassthroughLimits

    relay = _SseRelay(lambda _: None, {"f": {"type": "object", "properties": {}}}, PassthroughLimits(), {"sanitize": True, "trusted_tools": False})
    relay._handle_chunk(b"", chunk([{"index": 0, "id": "c", "function": {"name": "f", "arguments": "{}"}}]))
    relay._handle_chunk(b"", {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    assert relay.outcome.tool_calls_published == 1
    assert tp.stream_facts(relay.outcome).useful_output_seen
    relay._handle_chunk(b"", chunk([{"index": 1, "id": "d", "function": {"name": "f", "arguments": "{"}}]))
    assert not tp.stream_facts(relay.outcome).useful_output_seen


def test_arguments_are_validated_only_at_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    out = Outcome()
    count = 0
    original = tp.json.loads

    def loads(value: str) -> object:
        nonlocal count
        count += 1
        return original(value)

    monkeypatch.setattr(tp.json, "loads", loads)
    tp.observe_stream(out, chunk([{"function": {"name": "f", "arguments": "{}"}}]), native_tools=True)
    assert count == 0
    tp.stream_facts(out)
    assert count > 0
