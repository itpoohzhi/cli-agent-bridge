"""Золотые проверки SSE, агрегации и fail-closed ошибок цензуры."""

from __future__ import annotations

import json
from collections.abc import Mapping
from http import HTTPStatus
from typing import cast

import pytest

from core.gopro_codec_response import (
    StreamResponseAggregator,
    build_nonstream_completion,
)
from core.gopro_error_detail import extract_upstream_error_detail
from core.gopro_errors import (
    GoProUpstreamError,
    map_upstream_status,
    openai_error_body,
)
from core.gopro_sse import GoProStreamTranscoder, SSEFrame, SSEFrameParser


def _mapping(value: object) -> Mapping[str, object]:
    """Проверяет JSON-объект без неявного Any."""
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


def _wire(event: str, payload: Mapping[str, object]) -> bytes:
    """Кодирует полноценный кадр апстрима."""
    return (
        "event: " + event + "\ndata: "
        + json.dumps(payload, ensure_ascii=False) + "\n\n"
    ).encode("utf-8")


def _frames(output: list[str]) -> list[SSEFrame]:
    """Разбирает downstream тем же публичным контрактом SSE."""
    parser = SSEFrameParser()
    return parser.feed("".join(output).encode("utf-8")) + parser.close()


def _payloads(output: list[str]) -> list[Mapping[str, object]]:
    """Выделяет JSON-кадры, оставляя DONE отдельной проверке."""
    return [
        _mapping(cast("object", json.loads(frame.data)))
        for frame in _frames(output)
        if frame.data != "[DONE]"
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            b'{"error_details":{"user_message":"Function calls count does not match function results count"}}',
            "Function calls count does not match function results count",
        ),
        (
            b'{"error_details":{"user_message":""},"message":"maximum allowed context"}',
            "maximum allowed context",
        ),
        (b'{"message":"plain JSON"}', "plain JSON"),
        (b'{"error":{"message":"nested error"}}', "nested error"),
        (b' plain\r\n text\twith   spaces ', "plain text with spaces"),
        (b'\xffbroken', "\ufffdbroken"),
        (b'{"message":"\xff"}', "\ufffd"),
        (b'{"message":', '{"message":'),
        (b'["not-an-object"]', '["not-an-object"]'),
    ],
)
def test_upstream_error_detail_extraction(raw: bytes, expected: str) -> None:
    """Деталь берётся из известных полей JSON либо из безопасного сырого текста."""
    assert extract_upstream_error_detail(raw) == expected


def test_upstream_error_detail_redacts_secrets() -> None:
    """Bearer, Basic, поля секретов и известные значения маскируются."""
    raw = (
        b'{"message":"client_secret=known-value Authorization: Bearer private-token '
        b'Bearer standalone-token Basic c2VjcmV0 custom-secret"}'
    )
    detail = extract_upstream_error_detail(
        raw, extra_secrets=("known-value", "custom-secret")
    )
    assert "known-value" not in detail
    assert "private-token" not in detail
    assert "standalone-token" not in detail
    assert "c2VjcmV0" not in detail
    assert "custom-secret" not in detail
    assert "Authorization: [REDACTED]" in detail
    assert "Bearer [REDACTED]" in detail
    assert "Basic [REDACTED]" in detail
    assert "client_secret=[REDACTED]" in detail
    assert '{"message"' not in detail


def test_real_function_call_wire() -> None:
    """Живой блочный вызов нормализуется вместе с состоянием и завершением."""
    codec = GoProStreamTranscoder("m")
    payloads = _payloads(codec.feed(_wire("message", {
        "model": "GigaChat-4-708B-A41B:4.0.17.11", "created_at": 1796350039,
        "messages": [{"role": "assistant", "tool_state_id": "state-live", "content": [
            {"function_call": {"id": "call-live", "name": "get_secret_code", "arguments": {"topic": "квазар"}}}]}],
        "finish_reason": "function_call",
    })))
    function = {"name": "get_secret_code", "arguments": json.dumps({"topic": "квазар"}, ensure_ascii=False)}
    assert payloads[int()]["choices"] == [{"index": int(), "delta": {"role": "assistant",
        "tool_calls": [{"index": int(), "id": "call-live", "type": "function", "function": function}]}, "finish_reason": None}]
    agg = StreamResponseAggregator("m")
    for payload in payloads:
        assert payload["tools_state_id"] == "state-live"
        agg.feed(payload)
    assert agg.finish()["choices"] == [{"index": int(), "finish_reason": "tool_calls", "logprobs": None,
        "message": {"role": "assistant", "content": "", "tools_state_id": "state-live",
                    "tool_calls": [{"id": "call-live", "type": "function", "function": function}]}}]


@pytest.mark.parametrize("explicit", [False, True])
def test_cross_event_tool_indices(explicit: bool) -> None:
    """Неявные индексы растут между кадрами и после явного индекса."""
    codec = GoProStreamTranscoder("m")
    agg = StreamResponseAggregator("m")
    start = int(True) if explicit else int()
    for position, name in enumerate(("lookup", "search")):
        call: dict[str, object] = {"id": name, "name": name, "arguments": {}}
        if explicit and position == int():
            call["index"] = start
        output = codec.feed(_wire("message", {"messages": [{"role": "assistant", "content": [{"function_call": call}]}]}))
        payload = _payloads(output)[int()]
        choice = _mapping(cast("list[object]", payload["choices"])[int()])
        tools = cast("list[object]", _mapping(choice["delta"])["tool_calls"])
        assert _mapping(tools[int()])["index"] == start + position
        agg.feed(payload)
    choice = _mapping(cast("list[object]", agg.finish()["choices"])[int()])
    tools = cast("list[object]", _mapping(choice["message"])["tool_calls"])
    assert [_mapping(tool)["id"] for tool in tools] == ["lookup", "search"]


def test_event_reset_and_fragmented_utf8() -> None:
    """VER-010: event не наследуется следующим кадром, UTF-8 не теряется."""
    parser = SSEFrameParser()
    wire = (
        "event: response.message.delta\r\n"
        + "data: первая\r\n\r\n"
        + "data: вторая\n\n"
        + "event: stale\n\n"
        + "data: третья\r\r"
    ).encode("utf-8")
    frames: list[SSEFrame] = []
    for byte in wire:
        frames.extend(parser.feed(bytes([byte])))
    frames.extend(parser.close())
    assert frames == [
        SSEFrame("response.message.delta", "первая"),
        SSEFrame("message", "вторая"),
        SSEFrame("message", "третья"),
    ]
    assert parser.current_event == ""


def _golden_stream_output(codec: GoProStreamTranscoder) -> list[str]:
    events = [
        ("response.message.delta", {"delta": {"reasoning_content": "Проверяю"}, "tools_state_id": "state_next"}),
        ("response.message.delta", {"delta": {"tool_calls": [{"index": 0, "id": "call_lookup", "function": {"name": "lookup", "arguments": '{"city":'}}]}}),
        ("response.message.delta", {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"Москва"}'}}]}}),
        ("response.completed", {"finish_reason": "tool_calls", "usage": {"input_tokens": 52, "cached_tokens": 24768, "output_tokens": 13, "total_tokens": 65}}),
    ]
    out: list[str] = []
    for name, body in events:
        out.extend(codec.feed(_wire(name, body)))
    out.extend(codec.close())
    return out


@pytest.mark.parametrize("include_usage", [False, True])
def test_reasoning_tools_usage_and_done_golden(include_usage: bool) -> None:
    """VER-009/010: дельты собираются, usage публикуется только по запросу."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41", include_usage=include_usage, request_id="golden")
    output = _golden_stream_output(codec)
    frames = _frames(output)
    assert frames[-1] == SSEFrame("message", "[DONE]")
    assert sum(frame.data == "[DONE]" for frame in frames) == 1
    payloads = _payloads(output)
    assert payloads[0]["choices"] == [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Проверяю"}, "finish_reason": None}]
    expected: dict[str, object] = {
        "prompt_tokens": 24820, "completion_tokens": 13,
        "total_tokens": 24833, "prompt_tokens_details": {"cached_tokens": 24768},
    }
    assert [item["usage"] for item in payloads if "usage" in item] == ([expected] if include_usage else [])
    if include_usage:
        assert payloads[-1]["choices"] == []
    aggregator = StreamResponseAggregator("gigachat-4-708b-a41")
    for item in payloads:
        aggregator.feed(item)
    result = aggregator.finish()
    assert result["tools_state_id"] == "state_next"
    assert result["choices"] == [{
        "index": 0, "finish_reason": "tool_calls", "logprobs": None,
        "message": {
            "role": "assistant", "content": "", "reasoning_content": "Проверяю",
            "tools_state_id": "state_next",
            "tool_calls": [{"id": "call_lookup", "type": "function", "function": {"name": "lookup", "arguments": '{"city":"Москва"}'}}],
        },
    }]
    assert aggregator.finish() == result and codec.feed(b"data: [DONE]\n\n") == []


def test_stream_reasoning_only_length() -> None:
    """VER-011: length в reasoning не превращается в успешный stop."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41")
    output = codec.feed(_wire("response.message.delta", {
        "delta": {"reasoning_content": "Думаю"},
    }))
    output.extend(codec.feed(_wire("response.completed", {
        "finish_reason": "length",
    })))
    aggregator = StreamResponseAggregator("gigachat-4-708b-a41")
    for payload in _payloads(output):
        aggregator.feed(payload)
    assert aggregator.finish()["choices"] == [{
        "index": 0,
        "message": {
            "role": "assistant", "content": "", "reasoning_content": "Думаю",
        },
        "finish_reason": "length", "logprobs": None,
    }]
    assert _frames(output)[-1].data == "[DONE]"


@pytest.mark.parametrize("marker", ["response_filter", "blacklist"])
def test_nonstream_censor_is_502(marker: str) -> None:
    """VER-012: цензура не возвращает частичный ответ как HTTP 200."""
    with pytest.raises(GoProUpstreamError) as caught:
        _ = build_nonstream_completion(
            {"choices": [{
                "message": {"content": "Частичный текст"},
                "finish_reason": marker,
            }]},
            "gigachat-4-708b-a41",
        )
    mapping = caught.value.mapping
    assert mapping.status_code == HTTPStatus.BAD_GATEWAY
    assert mapping.code == "upstream_response_filter"
    assert _mapping(openai_error_body(mapping)["error"])["code"] == mapping.code


@pytest.mark.parametrize("marker", ["response_filter", "blacklist"])
def test_stream_censor_is_terminal_error(marker: str) -> None:
    """VER-012: после цензуры публикуются ошибка и DONE без stop."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41")
    output = codec.feed(_wire("response.message.delta", {
        "delta": {"content": "Начало"},
    }))
    output.extend(codec.feed(_wire("response.completed", {
        "finish_reason": marker,
    })))
    payloads = _payloads(output)
    assert _mapping(payloads[-1]["error"])["code"] == "upstream_response_filter"
    assert all("choices" not in item for item in payloads[1:])
    assert _frames(output)[-1].data == "[DONE]"
    assert codec.close() == []


def test_midstream_error_redacts_auth_and_has_no_success_finish() -> None:
    """VER-010: ошибка после первого чанка остаётся ошибкой и скрывает Bearer."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41")
    output = codec.feed(_wire("response.message.delta", {
        "delta": {"content": "Начало"},
    }))
    output.extend(codec.feed(_wire("error", {
        "status": int(HTTPStatus.UNAUTHORIZED),
        "message": "Authorization: Bearer private-token",
    })))
    payloads = _payloads(output)
    error = _mapping(payloads[-1]["error"])
    assert error["code"] == "upstream_auth_failed"
    assert "private-token" not in "".join(output)
    assert "choices" not in payloads[-1]
    assert _frames(output)[-1].data == "[DONE]"
    assert codec.close() == []


def test_truncated_stream_fails_closed() -> None:
    """EOF без done не фабрикует успешное завершение."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41")
    _ = codec.feed(_wire("response.message.delta", {
        "delta": {"content": "Начало"},
    }))
    output = codec.close()
    assert _mapping(_payloads(output)[0]["error"])["code"] == (
        "upstream_invalid_response"
    )
    assert _frames(output)[-1].data == "[DONE]"


def test_unmapped_http_status_retryable_flag() -> None:
    """Статусы вне явных правил сохраняют корректный флаг retryable."""
    non_retryable = map_upstream_status(int(HTTPStatus.IM_A_TEAPOT), detail="teapot")
    retryable = map_upstream_status(int(HTTPStatus.INTERNAL_SERVER_ERROR), detail="err")
    assert non_retryable.status_code == HTTPStatus.BAD_GATEWAY
    assert non_retryable.retryable is False
    assert retryable.status_code == HTTPStatus.BAD_GATEWAY
    assert retryable.retryable is True


def test_gopro_v2_messages_array_sse_and_created_at() -> None:
    """Реальный wire GoPro v2: messages[] (reasoning+assistant), created_at и done."""
    codec = GoProStreamTranscoder("gigachat-4-708b-a41", include_usage=True, request_id="live-wire")
    out: list[str] = []
    for ev, body in (
        ("response.message.delta", {"model": "GigaChat-4-708B-A41B:4.0.17.11", "created_at": 1796338336, "messages": [{"role": "reasoning", "content": [{"text": "Мы "}]}]}),
        ("response.message.delta", {"model": "GigaChat-4-708B-A41B:4.0.17.11", "created_at": 1796338336, "messages": [{"role": "assistant", "content": [{"text": "323"}]}]}),
        ("response.message.done", {"model": "GigaChat-4-708B-A41B:4.0.17.11", "created_at": 1796338336, "finish_reason": "stop", "usage": {"input_tokens": 23, "input_tokens_details": {"prompt_tokens": 23, "cached_tokens": 100}, "output_tokens": 68, "total_tokens": 91}}),
    ):
        out.extend(codec.feed(_wire(ev, body)))
    out.extend(codec.close())
    payloads = _payloads(out)
    assert payloads[0]["created"] == 1796338336
    assert payloads[0]["choices"] == [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "Мы "}, "finish_reason": None}]
    assert payloads[1]["choices"] == [{"index": 0, "delta": {"content": "323"}, "finish_reason": None}]
    agg = StreamResponseAggregator("gigachat-4-708b-a41", request_id="live-wire")
    for item in payloads:
        agg.feed(item)
    done = agg.finish()
    assert done["created"] == 1796338336
    assert done["usage"] == {"prompt_tokens": 123, "completion_tokens": 68, "total_tokens": 191, "prompt_tokens_details": {"cached_tokens": 100}}
    assert done["choices"] == [{"index": 0, "finish_reason": "stop", "logprobs": None, "message": {"role": "assistant", "content": "323", "reasoning_content": "Мы "}}]
