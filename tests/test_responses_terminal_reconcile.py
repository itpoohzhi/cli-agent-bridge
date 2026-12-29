"""Чистые тесты сверки терминальных Responses SSE событий и TerminalLedger."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from typing import Any

from core.responses_sse_transcoder import ResponsesSseLineReader
from core.responses_terminal_reconcile import TerminalLedger, reconcile_terminal


def _read_sse(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    wire = b"".join(
        (
            f"event: {event['type']}\r\n"
            f"data: {json.dumps(event, ensure_ascii=False)}\r\n\r\n"
        ).encode("utf-8")
        for event in events
    )
    reader = ResponsesSseLineReader(io.BytesIO(wire).readline, default_model="m")
    chunks: list[dict[str, Any]] = []
    done_count = 0
    for line in iter(reader.readline, b""):
        assert line.endswith(b"\n")
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip().decode("utf-8")
        if payload == "[DONE]":
            done_count += 1
        else:
            chunks.append(json.loads(payload))
    return chunks, done_count


def _collect_tool_calls(
    chunks: list[dict[str, Any]],
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, str]]:
    headers: dict[int, list[dict[str, Any]]] = {}
    args: dict[int, list[str]] = {}
    for chunk in chunks:
        for tc in chunk["choices"][0]["delta"].get("tool_calls", []):
            idx = tc["index"]
            if "id" in tc:
                headers.setdefault(idx, []).append(tc)
            part = tc.get("function", {}).get("arguments", "")
            if part:
                args.setdefault(idx, []).append(part)
    return headers, {idx: "".join(parts) for idx, parts in args.items()}


def test_ledger_observe_chunks_independent_channels() -> None:
    @dataclass(frozen=True, slots=True)
    class _StubCall:
        item_id: str
        output_index: int | None
        call_id: str
        name: str
        streamed: bool = False

    @dataclass(frozen=True, slots=True)
    class _StubState:
        ledger: TerminalLedger = TerminalLedger()
        calls: tuple[_StubCall, ...] = ()

    def _mk_chunk(_state: Any, delta: dict[str, Any]) -> dict[str, Any]:
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}

    ledger = TerminalLedger()
    assert not ledger.seen_text and not ledger.seen_reasoning
    noise = [
        "[DONE]",
        {"error": {"message": "x"}},
        {"choices": [{"delta": {"content": "", "reasoning_content": ""}}]},
    ]
    assert ledger.observe_chunks(noise) is ledger

    response = {
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "R"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "T"}]},
        ]
    }
    text_only = ledger.observe_chunks([_mk_chunk(None, {"content": "already"})])
    assert text_only.seen_text and not text_only.seen_reasoning
    _, chunks = reconcile_terminal(_StubState(ledger=text_only), response, _mk_chunk, _StubCall)
    assert [c["choices"][0]["delta"] for c in chunks] == [{"reasoning_content": "R"}]

    reason_only = ledger.observe_chunks([_mk_chunk(None, {"reasoning_content": "already"})])
    assert reason_only.seen_reasoning and not reason_only.seen_text
    _, chunks = reconcile_terminal(_StubState(ledger=reason_only), response, _mk_chunk, _StubCall)
    assert [c["choices"][0]["delta"] for c in chunks] == [{"content": "T"}]

    both = text_only.observe_chunks([_mk_chunk(None, {"reasoning_content": "already"})])
    assert both.seen_text and both.seen_reasoning
    _, chunks = reconcile_terminal(_StubState(ledger=both), response, _mk_chunk, _StubCall)
    assert chunks == []


def test_terminal_only_text_and_cached_tokens() -> None:
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_pong",
                    "created_at": 123,
                    "model": "gpt-5",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "PONG"}],
                        }
                    ],
                    "usage": {
                        "input_tokens": 3000,
                        "output_tokens": 5,
                        "total_tokens": 3005,
                        "input_tokens_details": {"cached_tokens": 2688},
                    },
                },
            }
        ]
    )
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "PONG"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["prompt_tokens_details"]["cached_tokens"] == 2688
    assert done_count == 1


def test_terminal_only_reasoning_and_tool_call() -> None:
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_rt",
                    "status": "completed",
                    "output": [
                        {
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": "plan"}],
                        },
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "lookup",
                            "arguments": '{"k":"v"}',
                        },
                    ],
                },
            }
        ]
    )
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert "".join(
        c["choices"][0]["delta"].get("reasoning_content", "") for c in chunks
    ) == "plan"
    headers, args = _collect_tool_calls(chunks)
    assert list(headers) == [0]
    assert len(headers[0]) == 1
    assert headers[0][0]["id"] == "call_1"
    assert headers[0][0]["function"] == {"name": "lookup", "arguments": ""}
    assert args == {0: '{"k":"v"}'}
    assert json.loads(args[0]) == {"k": "v"}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert done_count == 1


def test_no_duplicate_when_deltas_present() -> None:
    chunks, done_count = _read_sse(
        [
            {"type": "response.reasoning_text.delta", "delta": "think"},
            {"type": "response.output_text.delta", "delta": "hello"},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "reasoning",
                            "content": [{"type": "reasoning_text", "text": "think"}],
                        },
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "hello"}],
                        },
                    ],
                },
            },
        ]
    )
    assert "".join(
        c["choices"][0]["delta"].get("reasoning_content", "") for c in chunks
    ) == "think"
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "hello"
    assert done_count == 1


def test_reasoning_delta_then_terminal_text_and_reverse() -> None:
    terminal_output = [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "step1"}]},
        {"type": "message", "content": [{"type": "output_text", "text": "final"}]},
    ]
    c1, d1 = _read_sse(
        [
            {"type": "response.reasoning_text.delta", "delta": "step1"},
            {"type": "response.completed", "response": {"output": terminal_output}},
        ]
    )
    assert "".join(c["choices"][0]["delta"].get("reasoning_content", "") for c in c1) == "step1"
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in c1) == "final"
    assert d1 == 1

    c2, d2 = _read_sse(
        [
            {"type": "response.output_text.delta", "delta": "final"},
            {"type": "response.completed", "response": {"output": terminal_output}},
        ]
    )
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in c2) == "final"
    assert "".join(c["choices"][0]["delta"].get("reasoning_content", "") for c in c2) == "step1"
    assert d2 == 1


def test_dropped_orphan_arg_delta_does_not_poison_ledger() -> None:
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": '{"q":',
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "search",
                    "arguments": "",
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "search",
                            "arguments": '{"q":1}',
                        }
                    ]
                },
            },
        ]
    )
    headers, args = _collect_tool_calls(chunks)
    assert list(headers) == [0] and len(headers[0]) == 1
    assert args == {0: '{"q":1}'}
    assert json.loads(args[0]) == {"q": 1}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert done_count == 1


def test_shifted_output_index_two_pass_call_match() -> None:
    fc1 = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "fn1",
        "arguments": '{"a":1}',
    }
    fc2 = {
        "type": "function_call",
        "id": "fc_2",
        "call_id": "call_2",
        "name": "fn2",
        "arguments": '{"b":2}',
    }
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {**fc1, "arguments": ""},
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 1,
                "delta": '{"a":1}',
            },
            {"type": "response.completed", "response": {"output": [fc1, fc2]}},
        ]
    )
    headers, args = _collect_tool_calls(chunks)
    assert list(headers) == [0, 1]
    assert len(headers[0]) == 1 and headers[0][0]["id"] == "call_1"
    assert len(headers[1]) == 1 and headers[1][0]["id"] == "call_2"
    assert headers[1][0]["function"] == {"name": "fn2", "arguments": ""}
    assert args == {0: '{"a":1}', 1: '{"b":2}'}
    assert json.loads(args[0]) == {"a": 1}
    assert json.loads(args[1]) == {"b": 2}
    assert done_count == 1


def test_shifted_output_index_streamed_false_no_concat() -> None:
    fc1 = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "fn1",
        "arguments": '{"a":1}',
    }
    fc2 = {
        "type": "function_call",
        "id": "fc_2",
        "call_id": "call_2",
        "name": "fn2",
        "arguments": '{"b":2}',
    }
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {**fc1, "arguments": ""},
            },
            {"type": "response.completed", "response": {"output": [fc1, fc2]}},
        ]
    )
    headers, args = _collect_tool_calls(chunks)
    assert list(headers) == [0, 1]
    assert len(headers[0]) == 1 and headers[0][0]["id"] == "call_1"
    assert len(headers[1]) == 1 and headers[1][0]["id"] == "call_2"
    assert args == {0: '{"a":1}', 1: '{"b":2}'}
    assert json.loads(args[0]) == {"a": 1}
    assert json.loads(args[1]) == {"b": 2}
    assert done_count == 1


def test_added_call_without_arg_deltas_backfilled() -> None:
    chunks, done_count = _read_sse(
        [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "tool_x",
                    "arguments": "",
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "tool_x",
                            "arguments": '{"n":42}',
                        }
                    ]
                },
            },
        ]
    )
    headers, args = _collect_tool_calls(chunks)
    assert list(headers) == [0] and len(headers[0]) == 1
    assert headers[0][0]["id"] == "call_1"
    assert args == {0: '{"n":42}'}
    assert json.loads(args[0]) == {"n": 42}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert done_count == 1


def test_incomplete_empty_and_eof() -> None:
    inc_chunks, inc_done = _read_sse(
        [
            {
                "type": "response.incomplete",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "cut"}],
                        }
                    ],
                },
            }
        ]
    )
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in inc_chunks) == "cut"
    assert inc_chunks[-1]["choices"][0]["finish_reason"] == "length"
    assert inc_done == 1

    empty_chunks, empty_done = _read_sse(
        [{"type": "response.completed", "response": {"status": "completed", "output": []}}]
    )
    assert not any("content" in c["choices"][0]["delta"] for c in empty_chunks)
    assert empty_chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert empty_done == 1

    eof_chunks, eof_done = _read_sse(
        [{"type": "response.output_text.delta", "delta": "partial"}]
    )
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in eof_chunks) == "partial"
    assert eof_done == 0
