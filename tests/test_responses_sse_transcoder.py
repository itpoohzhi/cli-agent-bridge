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


def _replay_terminal(events: list, output: list, calls: tuple = ()) -> tuple:
    """Собирает увиденное клиентом: дельты потока плюс терминальный добор."""
    from core.responses_terminal_reconcile import TerminalLedger

    channels = {
        "response.output_text.delta": "content",
        "response.reasoning_summary_text.delta": "reasoning",
        "response.reasoning_text.delta": "reasoning",
        "response.function_call_arguments.delta": "arguments",
    }
    ledger = TerminalLedger()
    seen = {"content": "", "reasoning": "", "arguments": ""}
    call_ids: list[str] = []
    for kind, event in events:
        ledger = ledger.observe(kind, event, calls)
        seen[channels[kind]] += event["delta"]
    for delta in ledger.missing({"output": output}, calls)[0]:
        seen["content"] += delta.get("content", "")
        seen["reasoning"] += delta.get("reasoning_content", "")
        for call in delta.get("tool_calls", []):
            seen["arguments"] += call["function"]["arguments"]
            if "id" in call:
                call_ids.append(call["id"])
    return seen, call_ids


def _text_item(item_id: str, *texts: str) -> dict:
    parts = [{"type": "output_text", "text": text} for text in texts]
    return {"type": "message", "id": item_id, "content": parts}


def _reasoning_item(item_id: str, *texts: str) -> dict:
    parts = [{"type": "summary_text", "text": text} for text in texts]
    return {"type": "reasoning", "id": item_id, "summary": parts}


def test_terminal_reconcile_channels_are_independent() -> None:
    output = [_terminal_reasoning("think"), _terminal_message("PONG")]
    text_event = {"delta": "PONG", "output_index": 1, "content_index": 0}
    seen, _ = _replay_terminal([("response.output_text.delta", text_event)], output)
    assert (seen["content"], seen["reasoning"]) == ("PONG", "think")

    summary_event = {"delta": "think", "output_index": 0, "summary_index": 0}
    seen, _ = _replay_terminal(
        [("response.reasoning_summary_text.delta", summary_event)], output
    )
    assert (seen["content"], seen["reasoning"]) == ("PONG", "think")


def test_terminal_reconcile_text_items_and_parts() -> None:
    event = {
        "delta": "A",
        "item_id": "msg_1",
        "output_index": 0,
        "content_index": 0,
    }
    events = [("response.output_text.delta", event)]
    two_items = [_text_item("msg_1", "A"), _text_item("msg_2", "B")]
    assert _replay_terminal(events, two_items)[0]["content"] == "AB"
    two_parts = [_text_item("msg_1", "A", "B")]
    assert _replay_terminal(events, two_parts)[0]["content"] == "AB"
    same_text = [_text_item("msg_1", "A"), _text_item("msg_2", "A")]
    assert _replay_terminal(events, same_text)[0]["content"] == "AA"


def test_terminal_reconcile_reasoning_items_and_parts() -> None:
    event = {
        "delta": "A",
        "item_id": "rs_1",
        "output_index": 0,
        "summary_index": 0,
    }
    events = [("response.reasoning_summary_text.delta", event)]
    two_items = [_reasoning_item("rs_1", "A"), _reasoning_item("rs_2", "B")]
    assert _replay_terminal(events, two_items)[0]["reasoning"] == "AB"
    two_parts = [_reasoning_item("rs_1", "A", "B")]
    assert _replay_terminal(events, two_parts)[0]["reasoning"] == "AB"
    mixed = [_reasoning_item("rs_1", "A", "B"), _reasoning_item("rs_2", "C")]
    assert _replay_terminal(events, mixed)[0]["reasoning"] == "ABC"


def test_terminal_reconcile_partial_text_and_reasoning() -> None:
    text_event = {"delta": "PO", "output_index": 0, "content_index": 0}
    seen, _ = _replay_terminal(
        [("response.output_text.delta", text_event)], [_terminal_message("PONG")]
    )
    assert seen["content"] == "PONG"

    summary_event = {"delta": "thi", "output_index": 0, "summary_index": 0}
    seen, _ = _replay_terminal(
        [("response.reasoning_summary_text.delta", summary_event)],
        [_terminal_reasoning("think")],
    )
    assert seen["reasoning"] == "think"


def test_terminal_reconcile_partial_call_arguments() -> None:
    from types import SimpleNamespace

    call = SimpleNamespace(item_id="fc_1", output_index=0, streamed=True)
    event = {"delta": '{"q":', "item_id": "fc_1", "output_index": 0}
    seen, extra_ids = _replay_terminal(
        [("response.function_call_arguments.delta", event)],
        [_terminal_call('{"q":1}')],
        (call,),
    )
    # Заголовок call_abc уже выдан на output_item.added, повторного быть не должно.
    assert ["call_abc", *extra_ids] == ["call_abc"]
    assert seen["arguments"] == '{"q":1}'


def test_terminal_reconcile_unit_ledger_channels() -> None:
    from types import SimpleNamespace

    from core.responses_terminal_reconcile import TerminalLedger

    empty = TerminalLedger()
    text_kind = "response.output_text.delta"
    assert empty.observe(text_kind, {"delta": ""}) is empty
    assert empty.observe(text_kind, {}) is empty
    assert empty.observe("response.created", {"delta": "x"}) is empty
    text_seen = empty.observe(text_kind, {"delta": "x"})
    text_key = ("text", "", None, None)
    assert text_seen == TerminalLedger(((text_key, "x"),))
    more_text = text_seen.observe(text_kind, {"delta": "y"})
    assert more_text == TerminalLedger(((text_key, "xy"),))
    for kind, channel in (
        ("response.reasoning_text.delta", "rs_txt"),
        ("response.reasoning_summary_text.delta", "rs_sum"),
    ):
        seen = empty.observe(kind, {"delta": "x"})
        assert seen == TerminalLedger((((channel, "", None, None), "x"),))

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
    reasoning_seen = empty.observe(
        "response.reasoning_summary_text.delta", {"delta": "think"}
    )
    assert reasoning_seen.missing(both, ())[0] == [{"content": "PONG"}]
    # Расхождение текста не дублируется, но и не подавляет reasoning.
    assert text_seen.missing(both, ())[0] == [{"reasoning_content": "think"}]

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

    args_event = {"item_id": "fc_1", "output_index": 0, "arguments": "{}"}
    item_event = {"output_index": 0, "item": _terminal_call("{}")}
    for kind, event in (
        ("response.function_call_arguments.done", args_event),
        ("response.output_item.done", item_event),
    ):
        done_seen = empty.observe(kind, event, (pending,))
        assert done_seen == TerminalLedger(
            ((("call_args", "fc_1", 0, None), "{}"),)
        )
        assert done_seen.missing(response, (streamed,)) == ([], [])
        assert empty.observe(kind, event, (streamed,)) is empty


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


def test_terminal_reconcile_f039_shifted_output_index_text_and_reasoning() -> None:
    text_event = {
        "delta": "PONG",
        "item_id": "msg_1",
        "output_index": 1,
        "content_index": 0,
    }
    seen, _ = _replay_terminal(
        [("response.output_text.delta", text_event)], [_text_item("msg_1", "PONG")]
    )
    assert seen["content"] == "PONG"

    summary_event = {
        "delta": "think",
        "item_id": "rs_1",
        "output_index": 1,
        "summary_index": 0,
    }
    seen, _ = _replay_terminal(
        [("response.reasoning_summary_text.delta", summary_event)],
        [_reasoning_item("rs_1", "think")],
    )
    assert seen["reasoning"] == "think"

    run = _terminal_run(
        _terminal_text_delta("PONG", 1), _terminal_event(_terminal_message("PONG"))
    )
    assert run.content == "PONG"
    assert run.done == 1


def test_terminal_reconcile_f039_mismatched_or_missing_item_id_same_index() -> None:
    text_event = {
        "delta": "PONG",
        "item_id": "msg_a",
        "output_index": 0,
        "content_index": 0,
    }
    summary_event = {
        "delta": "think",
        "item_id": "rs_a",
        "output_index": 0,
        "summary_index": 0,
    }
    message = _text_item("msg_b", "PONG")
    reasoning = _reasoning_item("rs_b", "think")
    for drop_id in (False, True):
        if drop_id:
            del message["id"], reasoning["id"]
        seen, _ = _replay_terminal(
            [("response.output_text.delta", text_event)], [message]
        )
        assert seen["content"] == "PONG"
        seen, _ = _replay_terminal(
            [("response.reasoning_summary_text.delta", summary_event)], [reasoning]
        )
        assert seen["reasoning"] == "think"


def test_terminal_reconcile_f039_unindexed_multi_part_consumed_sequentially() -> None:
    kind = "response.output_text.delta"
    output = [_text_item("msg_1", "A", "B")]
    for address in ({"item_id": "msg_1", "output_index": 0}, {"output_index": 0}, {}):
        first = (kind, {**address, "delta": "A"})
        second = (kind, {**address, "delta": "B"})
        assert _replay_terminal([first, second], output)[0]["content"] == "AB"
        # Буфер израсходован однозначно: вторая часть досылается целиком.
        assert _replay_terminal([first], output)[0]["content"] == "AB"
        # Расхождение подавляет добор всех оставшихся кандидатов.
        unknown = (kind, {**address, "delta": "X"})
        assert _replay_terminal([unknown], output)[0]["content"] == "X"


def test_terminal_reconcile_f032_mixed_metadata_both_orders() -> None:
    from types import SimpleNamespace

    from core.responses_terminal_reconcile import TerminalLedger

    raw_reasoning = {
        "type": "reasoning",
        "id": "x_1",
        "content": [{"type": "reasoning_text", "text": "PONG"}],
    }
    call_item = {**_terminal_call("PONG"), "id": "x_1"}
    call = SimpleNamespace(item_id="x_1", output_index=0, streamed=True)
    call_tail = {"tool_calls": [{"index": 0, "function": {"arguments": "G"}}]}
    cases = (
        (
            "response.output_text.delta",
            "content_index",
            _text_item("x_1", "PONG"),
            {"content": "G"},
        ),
        (
            "response.reasoning_summary_text.delta",
            "summary_index",
            _reasoning_item("x_1", "PONG"),
            {"reasoning_content": "G"},
        ),
        (
            "response.reasoning_text.delta",
            "content_index",
            raw_reasoning,
            {"reasoning_content": "G"},
        ),
        ("response.function_call_arguments.delta", "unused", call_item, call_tail),
    )
    orders = ((("x_1", "PO"), ("", "N")), (("", "P"), ("x_1", "ON")))
    for kind, part_field, item, expected in cases:
        for order in orders:
            ledger = TerminalLedger()
            for item_id, text in order:
                event = {
                    "item_id": item_id,
                    "output_index": 0,
                    part_field: 0,
                    "delta": text,
                }
                ledger = ledger.observe(kind, event, (call,))
            assert ledger.missing({"output": [item]}, (call,))[0] == [expected]


def test_terminal_reconcile_f032_mixed_metadata_with_shifted_index() -> None:
    kind = "response.output_text.delta"
    address = {"output_index": 1, "content_index": 0}
    events = [
        (kind, {**address, "item_id": "msg_1", "delta": "PO"}),
        (kind, {**address, "delta": "N"}),
    ]
    output = [_text_item("msg_1", "PONG"), _text_item("msg_2", "B")]
    # Анонимный фрагмент принадлежит msg_1, хотя на позиции 1 теперь msg_2.
    assert _replay_terminal(events, output)[0]["content"] == "PONGB"
    assert _replay_terminal(events, output[:1])[0]["content"] == "PONG"


def test_terminal_reconcile_f032_ambiguous_anonymous_not_assigned_to_first() -> None:
    kind = "response.output_text.delta"
    output = [_text_item("msg_1", "XA"), _text_item("msg_2", "XB")]
    anonymous = {"delta": "X", "item_id": "", "content_index": 0}
    # Два кандидата: фрагмент не присваивается первому и ничего не дублируется.
    assert _replay_terminal([(kind, anonymous)], output)[0]["content"] == "X"

    # output_index делает кандидата единственным, второй элемент восстанавливается.
    indexed = {**anonymous, "output_index": 0}
    assert _replay_terminal([(kind, indexed)], output)[0]["content"] == "XAXB"

    # Невостребованный префикс подавляет добор целей без точного совпадения.
    orphan = {
        "delta": "XA",
        "item_id": "msg_x",
        "output_index": 7,
        "content_index": 0,
    }
    assert _replay_terminal([(kind, orphan)], output)[0]["content"] == "XA"


def test_terminal_reconcile_f001_call_args_delta_without_added_no_replay() -> None:
    from core.responses_terminal_reconcile import TerminalLedger

    kind = "response.function_call_arguments.delta"
    event = {"delta": '{"q":', "item_id": "fc_1", "output_index": 0}
    output = [_terminal_call('{"q":1}')]
    seen, call_ids = _replay_terminal([(kind, event)], output)
    assert call_ids == ["call_abc"]
    assert seen["arguments"] == '{"q":1}'

    deltas, _ = TerminalLedger().observe(kind, event).missing({"output": output}, ())
    assert len(deltas) == 2
    tail = {"index": 0, "function": {"arguments": "1}"}}
    assert deltas[1] == {"tool_calls": [tail]}


def test_terminal_reconcile_f001_undelivered_call_args_sent_in_full() -> None:
    # Автомат не передаёт клиенту дельту без output_item.added, поэтому
    # терминал обязан выдать аргументы целиком, а не только хвост '1}'.
    delta: dict[str, object] = {
        "type": "response.function_call_arguments.delta",
        "sequence_number": 1,
        "item_id": "fc_1",
        "output_index": 0,
        "delta": '{"q":',
    }
    run = _terminal_run(delta, _terminal_event(_terminal_call('{"q":1}')))
    assert run.call_ids == ["call_abc"]
    assert run.arguments == {0: '{"q":1}'}
    assert run.finish == ["tool_calls"]
    assert run.done == 1
