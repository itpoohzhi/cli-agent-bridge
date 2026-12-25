"""Boundary contracts for output-limit errors, retry observation and call counts."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

from http.client import HTTPResponse
from types import SimpleNamespace
from typing import cast, final
from unittest.mock import Mock

import pytest

from adapters.passthrough_adapter import PassthroughAdapter
from adapters.passthrough_terminal_policy import (
    TerminalCapture,
    observe_stream,
    published_call_count,
    stream_facts,
)
from core import fallback_http_hook as hook
from core.fallback_admission import build_fallback_admission_report
from core.http_usage import SseUsageMeta, error_wire_usage, terminal_chunk_metadata
from core.multimodal_input_policy import (
    MultimodalInputEstimate,
    candidate_admission_reason,
)
from core.output_budget_policy import resolve_output_budget
from core.request_retry_scope import (
    RequestRetryFlags,
    RequestRetryScope,
    _token,
    semantic_frame,
)
from core.request_retry_sink import RequestAttemptSink
from core.turn_terminal_facts import _as_sequence, classify_turn_terminal_outcome


def test_prepare_dispatch_request_keeps_budget_error_message() -> None:
    request: dict[str, object] = {"model": "a", "extra_body": {"max_tokens": -1}}
    expected = resolve_output_budget(request).error_message
    assert expected and expected != "Invalid output limit"
    _, err = hook._prepare_dispatch_request(request, "a")
    assert err is not None and err.status_code == 400
    payload = cast(dict[str, dict[str, object]], err.payload)
    assert payload["error"]["code"] == "invalid_output_limit"
    assert payload["error"]["message"] == expected


def test_observe_non_mapping_frame_commits_content() -> None:
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    scope.observe(b"data: []\n\n")
    assert scope.content_committed is True


def test_published_call_count_rejects_non_list_and_counts_ids() -> None:
    assert published_call_count("not-a-list") == 0
    assert published_call_count([{"id": "c1"}]) == 1


def test_semantic_frame_treats_non_mapping_choice_as_semantic() -> None:
    assert semantic_frame(b'data: {"choices": ["bad"]}\n\n') is True


def test_terminal_chunk_metadata_none_out_and_empty_tool_name() -> None:
    meta = SseUsageMeta(
        completion_id="r1", created=1, shown_model="m", finish_reason=None
    )
    chunk = terminal_chunk_metadata(meta, None)
    choices = cast(list[dict[str, object]], chunk["choices"])
    assert choices[0].get("finish_reason") is None
    chunk = terminal_chunk_metadata(meta, {"finish_reason": "stop"})
    choices = cast(list[dict[str, object]], chunk["choices"])
    assert choices[0].get("finish_reason") == "stop"
    s = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    s._observe_tools([{"index": 0, "function": {"name": "", "arguments": "{}"}}])
    assert s._valid_tools() is False


def test_retry_scope_token_and_partial_content_abort() -> None:
    s = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "high")
    s.observe(
        b'data: {"choices": [], '
        + b'"usage": {"completion_tokens": 10, "reasoning_tokens": 5}}\n\n'
    )
    assert (
        s.completion_tokens == 10 and s.reasoning_tokens == 5 and _token(True) is None
    )
    res = classify_turn_terminal_outcome(
        [{"choices": [{"delta": {"content": "partial"}}]}]
    )
    assert (
        res.outcome == "partial_content_abort"
        and res.replay_safe is False
        and res.useful_output_seen is False
    )
    assert _as_sequence("abc") is None and _as_sequence(123) is None
    assert classify_turn_terminal_outcome([{"choices": 123}]).outcome == "unknown_abort"


def test_error_wire_usage_reads_positive_mapping_usage() -> None:
    def _legacy(inp: object, out: object, _cache: object) -> dict[str, object]:
        return {"prompt_tokens": inp, "completion_tokens": out}

    def _int(val: object) -> int:
        return int(val) if isinstance(val, int) else 0

    res = error_wire_usage(
        {"usage": {"input_tokens": 5, "output_tokens": 7}},
        legacy_wire_fn=_legacy,
        counter_fn=_int,
    )
    assert res == {"prompt_tokens": 5, "completion_tokens": 7}


@final
class _StubSink:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def start(self, status: int, headers: list[tuple[str, str]]) -> None:
        _ = status, headers

    def write(self, data: bytes) -> None:
        self.writes.append(data)


def test_admission_quota_gt_attempts_and_flush_with_committed_reasoning() -> None:
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report("a", (), 1, network_quota_failures=2)
    inner = _StubSink()
    scope = RequestRetryScope(RequestRetryFlags(), "/v1/chat/completions", "m", "")
    sink = RequestAttemptSink(inner, scope)
    sink.scope.reasoning_seen = True
    sink.scope.content_committed = True
    sink.pending.extend(b"data: {}\n\n")
    sink._flush()
    assert sink.scope.tracker.snapshot().reasoning_bytes == 0
    assert inner.writes == [b"data: {}\n\n"]
    assert not sink.pending


@final
class _Outcome:
    finish_reason: str | None = None
    last_usage: dict[str, object] | None = None
    last_chunk: dict[str, object] | None = None
    tool_calls_published: int = 0
    terminal_outcome: str | None = None
    useful_output_seen: bool = False

    def __init__(self) -> None:
        self.terminal_capture: TerminalCapture = TerminalCapture()


def test_candidate_admission_image_limit_and_empty_finish_reason() -> None:
    estimate = MultimodalInputEstimate(
        image_count=2,
        text_characters=10,
        text_tokens=4,
        image_tokens=2048,
        estimated_input_tokens=2052,
    )
    assert (
        candidate_admission_reason(estimate, supports_images=True, max_images=1)
        == "image_limit_exceeded"
    )
    assert (
        candidate_admission_reason(
            estimate,
            supports_images=True,
            max_images=5,
            context_window=2000,
            output_tokens=500,
        )
        == "context_window_exceeded"
    )
    with pytest.raises(ValueError, match="nonnegative integers"):
        _ = candidate_admission_reason(estimate, supports_images=True, max_images=-1)
    out = _Outcome()
    observe_stream(
        out, {"choices": [{"delta": {"content": "hi"}, "finish_reason": ""}]}
    )
    assert out.finish_reason is None
    fn = {"name": "f", "arguments": "{}"}
    call = {"index": 0, "id": "c1", "type": "function", "function": fn}
    tc_chunk: dict[str, object] = {"choices": [{"delta": {"tool_calls": [call]}}]}
    out_nt = _Outcome()
    observe_stream(out_nt, tc_chunk, native_tools=False)
    assert out_nt.terminal_capture.valid_tool_count == 0
    observe_stream(out_nt, tc_chunk, native_tools=True)
    assert out_nt.terminal_capture.valid_tool_count == 0
    assert stream_facts(out_nt).tool_call_count == 1
    assert out_nt.terminal_capture.valid_tool_count == 1


def test_local_false_rejection_and_fail_context_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report(
            "a", [{"candidate": "m", "reason": "ok", "local": False}], 0
        )

    def _boom(*_args: object, **_kwargs: object) -> tuple[bytes, bool]:
        raise OSError("boom")

    captured: dict[str, object] = {}

    def _spy(*_args: object, **kwargs: object) -> bool:
        captured.update(kwargs)
        return False

    adapter = object.__new__(PassthroughAdapter)
    adapter.host = SimpleNamespace()
    monkeypatch.setattr(adapter, "_response_body", _boom)
    monkeypatch.setattr(adapter, "_response_error", _spy)
    resp = Mock(spec=HTTPResponse)
    sink = _StubSink()

    _ = adapter._respond_nonstream(
        resp, {}, sink, {"headers": {"X-Request-Id": "req-err-99"}}
    )
    assert captured["request_id"] == "req-err-99"

    captured.clear()
    _ = adapter._respond_nonstream(resp, {}, sink, {})
    assert captured["request_id"] == "-"


def test_admission_count_bounds_and_non200_affinity_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report("a", (), -1)
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report("a", (), True)
    with pytest.raises(ValueError):
        _ = build_fallback_admission_report("a", (), 0, max_rejections=0)

    calls: list[tuple[str, str, str]] = []

    def _record(resp_id: str, aff: str, *, scope: str = "") -> None:
        calls.append((resp_id, aff, scope))

    monkeypatch.setattr(
        "adapters.passthrough_adapter.register_response_affinity", _record
    )
    kw: dict[str, object] = {"affinity_uuid": "aff-1", "affinity_scope": "sc"}
    PassthroughAdapter._register_body_affinity(500, b'{"id": "resp-x"}', kw)
    assert calls == []
    PassthroughAdapter._register_body_affinity(200, b'{"id": "resp-x"}', kw)
    assert calls == [("resp-x", "aff-1", "sc")]
