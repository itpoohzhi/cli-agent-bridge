"""Контракт чистого OpenAI-кодека: история, бинарный reasoning и бюджеты."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from core.effort_policy import clamp_effort_downward
from core.gopro_codec_history import GoProRequestError
from core.gopro_codec_openai import build_gopro_openai_request
from core.gopro_limits import GoProLimits, load_gopro_limits
from core.provider_manifest import read_yaml_file

ROOT = Path(__file__).resolve().parents[2]
BODY: dict[str, object] = {"messages": [{"role": "user", "content": "Привет"}]}
TOOL: dict[str, object] = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}


def mapping(value: object) -> dict[str, object]:
    """Сужает тип JSON без Any."""
    assert isinstance(value, Mapping)
    return dict(cast("Mapping[str, object]", value))


@pytest.fixture
def limits() -> GoProLimits:
    """Читает лимиты из тех же файлов, что production."""
    defaults = mapping(cast("object", json.loads((ROOT / "adapters/gigachat_gopro_defaults.json").read_text())))
    manifest = mapping(cast("object", read_yaml_file(ROOT / "providers.d/gigachat-corp-openai.yaml")))
    return load_gopro_limits(defaults | mapping(mapping(manifest["transport"])["bridge"]))


def build(limits: GoProLimits, extra: Mapping[str, object]) -> dict[str, object]:
    """Декодирует результат для проверки wire-контракта."""
    raw = build_gopro_openai_request(BODY | dict(extra), "upstream", limits.default_max_tokens, limits,
                                     safe_input_tokens=limits.default_safe_input_tokens)
    return mapping(cast("object", json.loads(raw)))


@pytest.mark.parametrize("value", ["off", "none", "false", "disabled", " NONE ", {"enabled": False}, {"enabled": False, "effort": "high"}])
@pytest.mark.parametrize("field", ["reasoning_effort", "reasoning"])
def test_reasoning_off(limits: GoProLimits, value: object, field: str) -> None:
    assert build(limits, {field: value})["reasoning_effort"] == "off"


@pytest.mark.parametrize("value", ["minimal", "low", "medium", "high", "xhigh", "max", "ultra", " HIGH ", {"enabled": True}, {"enabled": True, "effort": None}, {"effort": "low"}])
@pytest.mark.parametrize("field", ["reasoning_effort", "reasoning"])
def test_reasoning_on(limits: GoProLimits, value: object, field: str) -> None:
    assert build(limits, {field: value})["reasoning_effort"] == "high"


@pytest.mark.parametrize("value", ["", "invalid", True, False, 4, [], {}, {"effort": "bogus"}])
def test_invalid_effort(limits: GoProLimits, value: object) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = build(limits, {"reasoning": value})
    assert caught.value.status == 400


def test_omission_and_priority(limits: GoProLimits) -> None:
    result = build(limits, {"reasoning_effort": "none", "reasoning": {"effort": "high"}})
    assert result["reasoning_effort"] == "off"
    result = build(limits, {})
    assert "reasoning_effort" not in result
    assert result["stream"] is True and result["stream_options"] == {"include_usage": True}
    assert result["max_tokens"] == limits.default_max_tokens


@pytest.mark.parametrize("field", [
    "tools", "tool_choice", "temperature", "top_p", "repetition_penalty",
    "seed", "stop", "response_format", "reasoning_effort", "reasoning",
])
def test_null_optional_is_omitted(limits: GoProLimits, field: str) -> None:
    assert build(limits, {field: None}) == build(limits, {})


def test_all_null_optionals_are_omitted(limits: GoProLimits) -> None:
    fields = ("tools", "tool_choice", "temperature", "top_p", "repetition_penalty",
              "seed", "stop", "response_format", "reasoning_effort", "reasoning")
    assert build(limits, dict.fromkeys(fields)) == build(limits, {})


def test_null_effort_falls_back_to_reasoning(limits: GoProLimits) -> None:
    assert build(limits, {"reasoning_effort": None, "reasoning": {"enabled": True, "effort": None}})["reasoning_effort"] == "high"
    assert build(limits, {"reasoning_effort": "low", "reasoning": None})["reasoning_effort"] == "high"


@pytest.mark.parametrize("effort", ["low", "medium"])
def test_catalog_preserves_enabled_effort(limits: GoProLimits, effort: str) -> None:
    manifest = mapping(cast("object", read_yaml_file(ROOT / "providers.d/gigachat-corp-openai.yaml")))
    model = mapping(mapping(manifest["models_overrides"])["gigachat-4-708b-a41-openai"])
    allowed = model["efforts"]
    assert allowed == ["off", "low", "medium", "high"]
    assert model["default_effort"] == "high"
    effective, clamped = clamp_effort_downward(effort, cast("list[str]", allowed), "high")
    assert (effective, clamped) == (effort, False)
    assert build(limits, {"reasoning_effort": effective})["reasoning_effort"] == "high"


def test_history_preserved_and_allowlisted(limits: GoProLimits) -> None:
    messages = [
        {"role": "system", "content": "s"}, {"role": "developer", "content": "d"},
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
        {"role": "assistant", "content": None, "name": "a", "reasoning_content": "think", "reasoning": "r",
         "tool_calls": [{"id": "call", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call", "content": "result"},
    ]
    assert build(limits, {"messages": messages})["messages"] == messages
    assert build(limits, {"messages": [{"role": "user", "content": "q", "secret": "drop"}]})["messages"] == [{"role": "user", "content": "q"}]


@pytest.mark.parametrize("value", [None, [], {}, "text", [None], [{}], [{"role": []}], [{"role": 2}], [{"role": "function"}]])
def test_invalid_messages(limits: GoProLimits, value: object) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = build(limits, {"messages": value})
    assert caught.value.status == 400


@pytest.mark.parametrize("model", ["", "  "])
def test_invalid_model(limits: GoProLimits, model: str) -> None:
    with pytest.raises(GoProRequestError):
        _ = build_gopro_openai_request(BODY, model, limits.default_max_tokens, limits, safe_input_tokens=limits.default_safe_input_tokens)


@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "10"])
def test_invalid_max_tokens(limits: GoProLimits, key: str, value: object) -> None:
    with pytest.raises(GoProRequestError):
        _ = build(limits, {key: value})


def test_token_clamp_and_priority(limits: GoProLimits) -> None:
    assert build(limits, {"max_tokens": limits.default_max_tokens * 2})["max_tokens"] == limits.default_max_tokens
    assert build(limits, {"max_completion_tokens": 7, "max_tokens": 9})["max_tokens"] == 7
    assert build(limits, {"max_completion_tokens": None, "max_tokens": 9})["max_tokens"] == 9
    raw = build_gopro_openai_request(BODY, "upstream", 5, limits, safe_input_tokens=limits.default_safe_input_tokens)
    assert mapping(cast("object", json.loads(raw)))["max_tokens"] == 5


@pytest.mark.parametrize("choice", ["auto", "none", "required", {"function": {"name": "lookup"}}, {"type": "function", "function": {"name": "lookup"}}])
@pytest.mark.parametrize("response_type", ["text", "json_object", "json_schema"])
def test_optional_fields(limits: GoProLimits, choice: object, response_type: str) -> None:
    extra: dict[str, object] = {
        "tools": [TOOL], "tool_choice": choice, "response_format": {"type": response_type},
        "temperature": 0.4, "top_p": 0.9, "repetition_penalty": 1.1, "stop": ["end"], "seed": 42,
    }
    result = build(limits, extra | {"untrusted": "drop"})
    assert all(result[key] == value for key, value in extra.items())
    assert "untrusted" not in result
    assert build(limits, {"stop": "end"})["stop"] == "end"


@pytest.mark.parametrize("extra", [
    {"tools": {}}, {"tools": [None]}, {"tools": [{"type": "other", "function": {"name": "f"}}]},
    {"tools": [{"function": {"name": ""}}]}, {"tools": [{"name": "f"}]},
    {"tool_choice": "required"}, {"tool_choice": {"function": {"name": "f"}}},
    {"tools": [], "tool_choice": "required"}, {"tool_choice": "bogus"},
    {"tools": [TOOL], "tool_choice": {"type": "other", "function": {"name": "f"}}},
    {"tools": [TOOL], "tool_choice": {"function": {"name": ""}}},
    {"response_format": {"type": "invalid"}},
    {"temperature": True}, {"temperature": float("inf")}, {"top_p": float("nan")},
    {"repetition_penalty": "1"}, {"seed": True}, {"seed": 2.5},
    {"stop": ""}, {"stop": []}, {"stop": [""]}, {"stop": [False]},
    {"messages": [{"role": "user", "content": object()}]},
])
def test_invalid_optional(limits: GoProLimits, extra: dict[str, object]) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = build(limits, extra)
    assert caught.value.status == 400


def test_budget_guards(limits: GoProLimits) -> None:
    with pytest.raises(GoProRequestError) as caught:
        _ = build_gopro_openai_request(BODY, "m", limits.default_max_tokens, limits, safe_input_tokens=1)
    assert (caught.value.status, caught.value.code) == (400, "context_length_exceeded")
    payload = build_gopro_openai_request(BODY, "m", limits.default_max_tokens, limits, safe_input_tokens=limits.default_safe_input_tokens)
    exact = replace(limits, max_body_bytes=len(payload))
    assert build_gopro_openai_request(BODY, "m", limits.default_max_tokens, exact, safe_input_tokens=limits.default_safe_input_tokens) == payload
    with pytest.raises(GoProRequestError) as caught:
        _ = build_gopro_openai_request(BODY, "m", limits.default_max_tokens, replace(exact, max_body_bytes=len(payload) - 1), safe_input_tokens=limits.default_safe_input_tokens)
    assert (caught.value.status, caught.value.code) == (413, "request_too_large")
