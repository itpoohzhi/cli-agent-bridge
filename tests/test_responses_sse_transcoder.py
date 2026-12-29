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


class _TerminalRun:
    """Свёртка чанков Chat Completions, полученных из транскодера."""

    def __init__(self) -> None:
        self.content: str = ""
        self.reasoning: str = ""
        self.roles: list[str] = []
        self.call_ids: list[str] = []
        self.arguments: dict[int, str] = {}
        self.finish: list[str] = []
        self.cached: list[int] = []
        self.done: int = 0

    def feed(self, item: object) -> None:
        """Учитывает один чанк: объект, SSE-строку или маркер [DONE]."""
        import json
        from typing import Any, cast

        if isinstance(item, bytes):
            item = item.decode()
        if isinstance(item, str):
            if "[DONE]" in item:
                self.done += 1
                return
            item = json.loads(item.strip().removeprefix("data:"))
        chunk = cast(dict[str, Any], item)
        details = (chunk.get("usage") or {}).get("prompt_tokens_details") or {}
        if "cached_tokens" in details:
            self.cached.append(details["cached_tokens"])
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("role"):
                self.roles.append(delta["role"])
            self.content += delta.get("content") or ""
            self.reasoning += delta.get("reasoning_content") or ""
            if choice.get("finish_reason"):
                self.finish.append(choice["finish_reason"])
            for call in delta.get("tool_calls") or []:
                if call.get("id"):
                    self.call_ids.append(call["id"])
                args = (call.get("function") or {}).get("arguments") or ""
                index = call["index"]
                self.arguments[index] = self.arguments.get(index, "") + args


def _terminal_run(*events: dict[str, object]) -> _TerminalRun:
    """Прогоняет события через ``_step``.

    Полные сигнатуры ``_State`` и ``_step`` автору тестов не были переданы,
    поэтому обязательные поля и аргументы подбираются по их именам и типам.
    """
    import copy
    import dataclasses
    import importlib
    import inspect
    from typing import Any, cast

    module = cast(Any, importlib.import_module("core.responses_sse_transcoder"))
    samples: dict[str, Any] = {"str": "test-model", "int": 0, "bool": False}
    values: dict[str, Any] = {}
    for field in dataclasses.fields(module._State):
        if field.name == "include_usage":
            values[field.name] = True
        elif (
            field.init
            and field.default is dataclasses.MISSING
            and field.default_factory is dataclasses.MISSING
        ):
            type_name = str(getattr(field.type, "__name__", field.type))
            values[field.name] = samples.get(type_name)
    state = module._State(**values)
    run = _TerminalRun()
    for event in events:
        kwargs: dict[str, Any] = {}
        for name, param in inspect.signature(module._step).parameters.items():
            if name == "state":
                kwargs[name] = state
            elif name in {"kind", "event_type"}:
                kwargs[name] = event["type"]
            elif name == "include_usage":
                kwargs[name] = True
            elif param.default is param.empty:
                kwargs[name] = copy.deepcopy(event)
        for part in module._step(**kwargs):
            if isinstance(part, module._State):
                state = part
            elif isinstance(part, (list, tuple)):
                for chunk in part:
                    run.feed(chunk)
    return run


def _terminal_event(
    *output: dict[str, object], status: str = "completed", cached: int = 0
) -> dict[str, object]:
    """Терминальное событие Responses с заданным output."""
    reason = {"reason": "max_output_tokens"} if status == "incomplete" else None
    return {
        "type": f"response.{status}",
        "sequence_number": 99,
        "response": {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": "test-model",
            "status": status,
            "error": None,
            "incomplete_details": reason,
            "output": list(output),
            "usage": {
                "input_tokens": 3000,
                "input_tokens_details": {"cached_tokens": cached},
                "output_tokens": 5,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 3005,
            },
        },
    }


def _terminal_message(text: str, status: str = "completed") -> dict[str, object]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": status,
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _terminal_reasoning(text: str) -> dict[str, object]:
    return {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [{"type": "summary_text", "text": text}],
    }


def _terminal_call(arguments: str, status: str = "completed") -> dict[str, object]:
    return {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_abc",
        "name": "lookup",
        "arguments": arguments,
        "status": status,
    }


def _terminal_text_delta(text: str, output_index: int = 0) -> dict[str, object]:
    return {
        "type": "response.output_text.delta",
        "sequence_number": 2,
        "item_id": "msg_1",
        "output_index": output_index,
        "content_index": 0,
        "delta": text,
    }


def _terminal_reasoning_delta(text: str) -> dict[str, object]:
    return {
        "type": "response.reasoning_summary_text.delta",
        "sequence_number": 1,
        "item_id": "rs_1",
        "output_index": 0,
        "summary_index": 0,
        "delta": text,
    }


def test_terminal_reconcile_unit_ledger_channels() -> None:
    from types import SimpleNamespace

    from core.responses_terminal_reconcile import TerminalLedger

    empty = TerminalLedger()
    text_kind = "response.output_text.delta"
    assert empty.observe(text_kind, {"delta": ""}) is empty
    assert empty.observe(text_kind, {}) is empty
    assert empty.observe("response.created", {"delta": "x"}) is empty
    text_seen = empty.observe(text_kind, {"delta": "x"})
    assert text_seen == TerminalLedger(seen_text=True)
    assert text_seen.observe(text_kind, {"delta": "y"}) is text_seen
    for kind in (
        "response.reasoning_text.delta",
        "response.reasoning_summary_text.delta",
    ):
        seen = empty.observe(kind, {"delta": "x"})
        assert seen == TerminalLedger(seen_reasoning=True)

    message = _terminal_message("PONG")
    reasoning = _terminal_reasoning("think")
    both = {"output": [reasoning, message]}
    assert empty.missing({"output": []}, ()) == ([], [])
    assert empty.missing({}, ()) == ([], [])
    assert empty.missing({"output": [message]}, ())[0] == [{"content": "PONG"}]
    assert empty.missing({"output": [reasoning]}, ())[0] == [
        {"reasoning_content": "think"}
    ]
    assert empty.missing(both, ())[0] == [
        {"reasoning_content": "think"},
        {"content": "PONG"},
    ]
    reasoning_seen = TerminalLedger(seen_reasoning=True)
    assert reasoning_seen.missing(both, ())[0] == [{"content": "PONG"}]
    assert text_seen.missing(both, ())[0] == []

    response = {"output": [_terminal_call("{}")]}
    head = {
        "index": 0,
        "id": "call_abc",
        "type": "function",
        "function": {"name": "lookup", "arguments": ""},
    }
    tail = {"index": 0, "function": {"arguments": "{}"}}
    deltas, updates = empty.missing(response, ())
    assert deltas == [{"tool_calls": [head]}, {"tool_calls": [tail]}]
    assert updates == [(0, "fc_1", 0, "call_abc", "lookup", "{}", True)]

    pending = SimpleNamespace(item_id="fc_1", output_index=0, streamed=False)
    deltas, updates = empty.missing(response, (pending,))
    assert deltas == [{"tool_calls": [tail]}]
    assert [update[-1] for update in updates] == [False]

    streamed = SimpleNamespace(item_id="fc_1", output_index=0, streamed=True)
    assert empty.missing(response, (streamed,)) == ([], [])


def test_terminal_reconcile_terminal_only_text_and_cached_tokens() -> None:
    run = _terminal_run(_terminal_event(_terminal_message("PONG"), cached=2688))
    assert run.roles == ["assistant"]
    assert run.content == "PONG"
    assert run.finish == ["stop"]
    assert run.cached and set(run.cached) == {2688}
    assert run.done == 1


def test_terminal_reconcile_terminal_only_reasoning_and_tool_call() -> None:
    arguments = '{"q": 1}'
    run = _terminal_run(
        _terminal_event(_terminal_reasoning("think"), _terminal_call(arguments))
    )
    assert run.roles == ["assistant"]
    assert run.reasoning == "think"
    assert run.content == ""
    assert run.call_ids == ["call_abc"]
    assert run.arguments == {0: arguments}
    assert run.finish == ["tool_calls"]
    assert run.done == 1


def test_terminal_reconcile_no_duplicates_when_deltas_present() -> None:
    run = _terminal_run(
        _terminal_reasoning_delta("think"),
        _terminal_text_delta("PO", 1),
        _terminal_text_delta("NG", 1),
        _terminal_event(_terminal_reasoning("think"), _terminal_message("PONG")),
    )
    assert run.roles == ["assistant"]
    assert run.reasoning == "think"
    assert run.content == "PONG"
    assert run.finish == ["stop"]


def test_terminal_reconcile_reasoning_delta_text_terminal_only() -> None:
    run = _terminal_run(
        _terminal_reasoning_delta("think"),
        _terminal_event(_terminal_reasoning("think"), _terminal_message("PONG")),
    )
    assert run.reasoning == "think"
    assert run.content == "PONG"
    assert run.finish == ["stop"]


def test_terminal_reconcile_added_call_without_arg_deltas_backfilled() -> None:
    arguments = '{"q": 1}'
    added: dict[str, object] = {
        "type": "response.output_item.added",
        "sequence_number": 1,
        "output_index": 0,
        "item": _terminal_call("", "in_progress"),
    }
    run = _terminal_run(added, _terminal_event(_terminal_call(arguments)))
    assert run.call_ids == ["call_abc"]
    assert run.arguments == {0: arguments}
    assert run.finish == ["tool_calls"]
    assert run.done == 1


def test_terminal_reconcile_incomplete_and_empty_and_eof() -> None:
    partial = _terminal_run(
        _terminal_event(_terminal_message("PAR", "incomplete"), status="incomplete")
    )
    assert partial.content == "PAR"
    assert len(partial.finish) == 1

    # Пустой output не даёт полезных дельт: решение о 502 остаётся агрегатору.
    empty = _terminal_run(_terminal_event())
    assert empty.content == ""
    assert empty.reasoning == ""
    assert empty.call_ids == []

    broken = _terminal_run(_terminal_text_delta("PO"))
    assert broken.content == "PO"
    assert broken.finish == []
    assert broken.done == 0
