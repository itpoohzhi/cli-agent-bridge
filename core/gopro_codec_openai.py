"""Чистый allowlist-кодек корпоративного OpenAI API с бинарным reasoning."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from http import HTTPStatus
from typing import cast

from core.gopro_codec_history import GoProRequestError
from core.gopro_codec_images import (
    ImageBudget,
    normalize_image_url_block,
    strip_image_urls_for_budget,
)
from core.gopro_limits import GoProLimits
from core.gopro_shared import thinking_disabled_effort

__all__ = ["build_gopro_openai_request"]


def _invalid(context: str) -> GoProRequestError:
    """Возвращает безопасную ошибку без клиентских данных."""
    return GoProRequestError(HTTPStatus.BAD_REQUEST, f"{context}: неверное значение")


def _mapping(value: object, context: str) -> Mapping[str, object]:
    """Требует JSON-объект со строковыми ключами."""
    if not isinstance(value, dict):
        raise _invalid(context)
    mapping = cast("dict[object, object]", value)
    if any(not isinstance(key, str) for key in mapping):
        raise _invalid(context)
    return cast("Mapping[str, object]", mapping)


def _text(value: object, context: str) -> str:
    """Требует непустую строку."""
    if not isinstance(value, str) or not value.strip():
        raise _invalid(context)
    return value


def _number(value: object, context: str) -> float:
    """Проверяет конечное число, исключая bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(context)
    try:
        number = float(value)
    except OverflowError:
        raise _invalid(context) from None
    if not math.isfinite(number):
        raise _invalid(context)
    return number


def _max_tokens(body: Mapping[str, object], catalog: int, limits: GoProLimits) -> int:
    """Разрешает приоритет completion/legacy с потолком каталога."""
    if catalog <= int():
        raise ValueError("catalog_max_tokens должен быть > 0")
    raw = body.get("max_completion_tokens")
    if raw is None:
        raw = body.get("max_tokens")
    if raw is None:
        return min(limits.default_max_tokens, catalog)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= int():
        raise _invalid("max_tokens")
    return min(raw, catalog)


def _guard_prompt_chars(
    messages: list[dict[str, object]], tools: list[dict[str, object]] | None,
    safe_input_tokens: int, limits: GoProLimits,
) -> None:
    """Применяет ту же PoC-калибровку бюджета, что кодек GoPro v2."""
    if safe_input_tokens <= int():
        raise ValueError("safe_input_tokens должен быть > 0")
    stripped, image_count = strip_image_urls_for_budget(messages)
    measured: dict[str, object] = {"messages": stripped}
    if tools is not None:
        measured["tools"] = tools
    chars = len(_serialize(measured).decode("utf-8")) + image_count * limits.image_budget_chars
    if chars > safe_input_tokens * limits.poc_prompt_chars // limits.poc_prompt_tokens:
        raise GoProRequestError(HTTPStatus.BAD_REQUEST, "messages: превышен бюджет", code="context_length_exceeded")


def _content(
    value: object, role: str, limits: GoProLimits, budget: ImageBudget,
) -> object:
    """Допускает текст и проверенные image_url; null разрешён для assistant/tool."""
    if isinstance(value, str) or (value is None and role in ("assistant", "tool")):
        return value
    if not isinstance(value, list):
        raise _invalid("messages.content")
    normalized: list[dict[str, object]] = []
    for item in cast("list[object]", value):
        block = _mapping(item, "messages.content")
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise _invalid("messages.content")
            normalized.append({"type": "text", "text": text})
        elif block_type == "image_url":
            normalized.append(normalize_image_url_block(block, role, limits, budget))
        else:
            raise _invalid("messages.content")
    return normalized


def _messages(raw: object, limits: GoProLimits) -> list[dict[str, object]]:
    """Сохраняет стандартные сообщения и нормализует content по allowlist."""
    if not isinstance(raw, list) or not raw:
        raise _invalid("messages")
    budget = ImageBudget()
    messages: list[dict[str, object]] = []
    for item in cast("list[object]", raw):
        message = _mapping(item, "messages")
        role = message.get("role")
        if not isinstance(role, str) or role not in ("system", "developer", "user", "assistant", "tool"):
            raise _invalid("messages.role")
        normalized_content = _content(message.get("content"), role, limits, budget)
        entry = {k: v for k, v in message.items() if k in (
            "role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content", "reasoning",
        )}
        if "content" in entry:
            entry["content"] = normalized_content
        messages.append(entry)
    return messages


def _effort(body: Mapping[str, object]) -> str | None:
    """Нормализует reasoning в off/high: upstream не выключает мысль через none."""
    if body.get("reasoning_effort") is None and body.get("reasoning") is None:
        return thinking_disabled_effort(body)
    raw = body.get("reasoning_effort")
    if raw is None:
        raw = body.get("reasoning")
    if isinstance(raw, Mapping):
        reasoning = _mapping(cast("object", raw), "reasoning")
        if reasoning.get("enabled") is False:
            return "off"
        raw = reasoning.get("effort")
        if raw is None and reasoning.get("enabled") is True:
            return "high"
    value = _text(raw, "reasoning_effort").strip().lower()
    if value in ("off", "none", "false", "disabled"):
        return "off"
    if value in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        return "high"
    raise _invalid("reasoning_effort")


def _function(raw: object, context: str) -> None:
    """Проверяет стандартный дескриптор функции без изменения схемы."""
    entry = _mapping(raw, context)
    if "type" in entry and entry["type"] != "function":
        raise _invalid(context)
    _ = _text(_mapping(entry.get("function"), context).get("name"), context)


def _tools(body: Mapping[str, object]) -> list[dict[str, object]] | None:
    """Проверяет список инструментов и сохраняет стандартную вложенность."""
    raw = body.get("tools")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise _invalid("tools")
    tools: list[dict[str, object]] = []
    for item in cast("list[object]", raw):
        _function(item, "tools.function")
        tools.append(dict(_mapping(item, "tools")))
    return tools


def _choice(body: Mapping[str, object], tools: list[dict[str, object]] | None) -> object:
    """Проверяет выбор инструмента и обязательность списка tools."""
    choice = body.get("tool_choice")
    if isinstance(choice, Mapping):
        selected = _mapping(cast("object", choice), "tool_choice")
        if selected.get("type") not in (None, "function"):
            raise _invalid("tool_choice")
        _ = _text(_mapping(selected.get("function"), "tool_choice.function").get("name"), "tool_choice")
        if not tools:
            raise _invalid("tool_choice.tools")
        return dict(selected)
    if choice not in ("auto", "none", "required"):
        raise _invalid("tool_choice")
    if choice == "required" and not tools:
        raise _invalid("tool_choice.tools")
    return choice


def _optional(body: Mapping[str, object], request: dict[str, object]) -> None:
    """Копирует только проверенные стандартные параметры."""
    for key in ("parallel_tool_calls", "profanity_check"):
        if key in body:
            if not isinstance(body[key], bool):
                raise _invalid(key)
            request[key] = body[key]
    for key in ("temperature", "top_p", "repetition_penalty"):
        if (val := body.get(key)) is not None:
            request[key] = _number(val, key)
    if (seed := body.get("seed")) is not None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise _invalid("seed")
        request["seed"] = seed
    if (stop := body.get("stop")) is not None:
        if isinstance(stop, str):
            _ = _text(stop, "stop")
        elif isinstance(stop, list) and stop:
            for item in cast("list[object]", stop):
                _ = _text(item, "stop")
        else:
            raise _invalid("stop")
        request["stop"] = stop
    if (val := body.get("response_format")) is not None:
        schema = _mapping(val, "response_format")
        if schema.get("type") not in ("text", "json_object", "json_schema"):
            raise _invalid("response_format")
        request["response_format"] = dict(schema)


def _serialize(request: Mapping[str, object]) -> bytes:
    """Отвергает не-JSON и NaN без раскрытия исходного тела."""
    try:
        return json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise _invalid("body JSON") from None


def build_gopro_openai_request(
    openai_body: Mapping[str, object], upstream_model: str, catalog_max_tokens: int,
    limits: GoProLimits, *, safe_input_tokens: int,
) -> bytes:
    """Собирает стандартный OpenAI SSE-запрос с бюджетами из SSOT."""
    model = _text(upstream_model, "upstream_model")
    messages = _messages(openai_body.get("messages"), limits)
    tools = _tools(openai_body)
    request: dict[str, object] = {
        "model": model, "messages": messages, "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": _max_tokens(openai_body, catalog_max_tokens, limits),
    }
    if tools is not None:
        request["tools"] = tools
    if openai_body.get("tool_choice") is not None:
        request["tool_choice"] = _choice(openai_body, tools)
    effort = _effort(openai_body)
    if effort is not None:
        request["reasoning_effort"] = effort
    _optional(openai_body, request)
    payload = _serialize(request)
    _guard_prompt_chars(messages, tools, safe_input_tokens, limits)
    if len(payload) > limits.max_body_bytes:
        raise GoProRequestError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body: превышен лимит", code="request_too_large")
    return payload
