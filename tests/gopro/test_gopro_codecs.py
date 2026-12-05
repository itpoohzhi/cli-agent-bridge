"""Золотые проверки истории, опций, usage и посимвольного предохранителя."""

from __future__ import annotations

import json
from collections.abc import Mapping
from http import HTTPStatus
from pathlib import Path
from typing import cast

import pytest
import yaml

from core.gopro_codec_history import GoProRequestError, convert_messages
from core.gopro_codec_options import build_gopro_request
from core.gopro_codec_response import build_nonstream_completion
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.gopro_usage import normalize_gopro_usage


def _mapping(value: object) -> Mapping[str, object]:
    """Проверяет структуру JSON без Any и Unknown."""
    assert isinstance(value, Mapping)
    return cast("Mapping[str, object]", value)


@pytest.fixture
def limits() -> GoProLimits:
    """Читает эксплуатационные значения только из проектных SSOT."""
    root = Path(__file__).resolve().parents[2]
    defaults = _mapping(
        cast(
            "object",
            json.loads(
                (root / "adapters/gigachat_gopro_defaults.json").read_text(
                    encoding="utf-8"
                )
            ),
        )
    )
    manifest = _mapping(
        cast(
            "object",
            yaml.safe_load(
                (root / "providers.d/gigachat-corp.yaml").read_text(
                    encoding="utf-8"
                )
            ),
        )
    )
    bridge = _mapping(_mapping(manifest["transport"])["bridge"])
    return load_gopro_limits({**defaults, **bridge})


def _request(
    limits: GoProLimits, extra: Mapping[str, object]
) -> Mapping[str, object]:
    """Собирает запрос с минимальной валидной историей."""
    body: dict[str, object] = {
        "messages": [{"role": "user", "content": "Привет"}],
        **extra,
    }
    encoded = build_gopro_request(
        body,
        "GigaChat-4-708B-A41B",
        limits.default_max_tokens,
        limits,
        safe_input_tokens=limits.default_safe_input_tokens,
    )
    return _mapping(cast("object", json.loads(encoded)))


def test_history_golden() -> None:
    """VER-006: reasoning предшествует вызову, результат связан по id."""
    messages: list[object] = [
        {"role": "developer", "content": "Правила"},
        {"role": "user", "content": [{"type": "text", "text": "Вопрос"}]},
        {
            "role": "assistant",
            "content": "Проверяю",
            "reasoning_content": "Нужен инструмент",
            "tool_calls": [
                {
                    "id": "call_lookup",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"city":"Москва"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_lookup", "content": "найдено"},
    ]
    assert convert_messages(messages) == [
        {"role": "system", "content": [{"type": "text", "text": "Правила"}]},
        {"role": "user", "content": [{"type": "text", "text": "Вопрос"}]},
        {"role": "reasoning", "content": [{"text": "Нужен инструмент"}]},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Проверяю"}, {
                "function_call": {"id": "call_lookup", "name": "lookup", "arguments": {"city": "Москва"}},
            }],
        },
        {"role": "tool", "content": [{"function_result": {"id": "call_lookup", "name": "lookup", "result": '"найдено"'}}]},
    ]


@pytest.mark.parametrize("arguments", ['{"secret":', "[]", "null"])
def test_invalid_tool_arguments_are_400(arguments: str) -> None:
    """VER-006: повреждённые или не объектные аргументы отклоняются."""
    with pytest.raises(GoProRequestError) as caught:
        _ = convert_messages([
            {
                "role": "assistant",
                "tool_calls": [{
                    "id": "call_lookup",
                    "function": {"name": "lookup", "arguments": arguments},
                }],
            }
        ])
    assert caught.value.status == HTTPStatus.BAD_REQUEST
    assert "secret" not in caught.value.message


def test_unknown_tool_call_id_is_400() -> None:
    """VER-006: tool-ответ без предшествующего вызова отклоняется 400."""
    with pytest.raises(GoProRequestError) as caught:
        _ = convert_messages([
            {"role": "tool", "tool_call_id": "missing_call", "content": "x"}
        ])
    assert caught.value.status == HTTPStatus.BAD_REQUEST


def test_options_golden(limits: GoProLimits) -> None:
    """VER-006: allowlist полей, инструменты, формат и алиас state id."""
    assert _request(limits, {
        "stream": False,
        "stream_options": {"include_usage": True},
        "metadata": {"private": "discard"},
        "seed": 7,
        "tool_state_id": "state_previous",
        "tools": [{
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "Поиск",
                "parameters": {"type": "object", "additionalProperties": False},
            },
        }],
        "response_format": {"type": "json_object"},
    }) == {
        "model": "GigaChat-4-708B-A41B",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Привет"}]}],
        "stream": True,
        "model_options": {"max_tokens": limits.default_max_tokens},
        "tools": [{"functions": {"specifications": [{
            "name": "lookup", "description": "Поиск",
            "parameters": {"type": "object", "additionalProperties": False},
        }]}}],
        "tool_config": {"mode": "auto"},
        "tools_state_id": "state_previous",
        "response_format": {"type": "json_object"},
    }


@pytest.mark.parametrize(
    ("effort", "expected"),
    [
        ("off", "off"), ("low", "low"), ("medium", "medium"),
        ("high", "high"), ("none", "off"), ("minimal", "low"),
        ("xhigh", "high"),
    ],
)
def test_effort_mapping(
    limits: GoProLimits, effort: str, expected: str
) -> None:
    """VER-007: канонические уровни и документированные алиасы."""
    for extra in (
        {"reasoning_effort": effort},
        {"reasoning": {"effort": effort}},
    ):
        result = _request(limits, extra)
        assert result["model_options"] == {
            "max_tokens": limits.default_max_tokens,
            "reasoning": {"effort": expected},
        }


@pytest.mark.parametrize(
    "extra",
    [
        {"reasoning_effort": "unsupported"},
        {"reasoning_effort": False},
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": True},
        {"max_completion_tokens": 0, "max_tokens": 13},
        {"max_completion_tokens": "13", "max_tokens": 13},
        {"response_format": {"type": "unsupported"}},
    ],
)
def test_invalid_options_are_400(
    limits: GoProLimits, extra: dict[str, object]
) -> None:
    """VER-007/008: ошибочное приоритетное поле не маскируется fallback."""
    with pytest.raises(GoProRequestError) as caught:
        _ = _request(limits, extra)
    assert caught.value.status == HTTPStatus.BAD_REQUEST


def test_token_presence_precedence_and_clamp(limits: GoProLimits) -> None:
    """VER-008: отсутствие, null, приоритет и каталоговый потолок в model_options."""
    assert limits.default_max_tokens == 65536
    for extra, expected in (
        ({}, limits.default_max_tokens),
        ({"max_tokens": None}, limits.default_max_tokens),
        ({"max_tokens": 13}, 13),
        ({"max_tokens": 52, "max_completion_tokens": 13}, 13),
        ({"max_tokens": 13, "max_completion_tokens": None}, 13),
        ({"max_tokens": limits.default_max_tokens + 1}, limits.default_max_tokens),
    ):
        req = _request(limits, extra)
        assert "max_tokens" not in req
        assert _mapping(req["model_options"])["max_tokens"] == expected


def test_usage_poc_golden_and_repeatability() -> None:
    """VER-009: кэш прибавляется один раз, исходный usage не мутирует."""
    raw: dict[str, object] = {
        "input_tokens": 52, "cached_tokens": 24768,
        "output_tokens": 13, "total_tokens": 65,
    }
    snapshot = dict(raw)
    expected: dict[str, object] = {
        "prompt_tokens": 24820,
        "prompt_tokens_details": {"cached_tokens": 24768},
        "completion_tokens": 13,
        "total_tokens": 24833,
    }
    assert normalize_gopro_usage(raw) == expected
    assert normalize_gopro_usage(raw) == expected
    assert raw == snapshot


def test_nonstream_reasoning_only_length() -> None:
    """VER-011: исчерпание бюджета в reasoning сохраняет пустой content."""
    result = build_nonstream_completion(
        {"choices": [{
            "message": {"reasoning_content": "Размышление"},
            "finish_reason": "length",
        }]},
        "gigachat-4-708b-a41",
        request_id="golden",
    )
    assert result["choices"] == [{
        "index": 0,
        "message": {
            "role": "assistant", "content": "",
            "reasoning_content": "Размышление",
        },
        "finish_reason": "length", "logprobs": None,
    }]


def test_presend_character_guard_boundary(limits: GoProLimits) -> None:
    """Бюджет 393216 учитывает сериализованные историю и tools до отправки."""
    assert limits.default_safe_input_tokens == 393216
    budget = (
        limits.default_safe_input_tokens
        * limits.poc_prompt_chars // limits.poc_prompt_tokens
    )
    empty: dict[str, object] = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": ""}]}],
        "tools": [{"functions": {"specifications": [{"name": "lookup", "parameters": {"type": "object"}}]}}],
    }
    overhead = len(json.dumps(
        empty, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ))
    text = "я" * (budget - overhead)
    extra: dict[str, object] = {
        "messages": [{"role": "user", "content": text}],
        "tools": [{"name": "lookup", "parameters": {"type": "object"}}],
    }
    assert _request(limits, extra)["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": text}]}
    ]
    extra["messages"] = [{"role": "user", "content": text + "я"}]
    with pytest.raises(GoProRequestError) as caught:
        _ = _request(limits, extra)
    assert caught.value.status == HTTPStatus.BAD_REQUEST
    assert caught.value.code == "context_length_exceeded"
