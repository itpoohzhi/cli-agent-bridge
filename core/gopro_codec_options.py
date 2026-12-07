"""Кодек опций GoPro v2: allowlist, stream=true, пороги из GoProLimits и каталога."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from http import HTTPStatus
from typing import cast

from core.gopro_codec_history import GoProRequestError, convert_messages
from core.gopro_limits import GoProLimits
from core.gopro_shared import thinking_disabled_effort

__all__ = ["build_gopro_request"]

_BAD_REQUEST: int = int(HTTPStatus.BAD_REQUEST)
_PAYLOAD_TOO_LARGE: int = int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
_SEPARATORS: tuple[str, str] = (",", ":")
_SAMPLING_KEYS: tuple[str, ...] = ("temperature", "top_p", "repetition_penalty")
_EFFORT_ALIASES: Mapping[str, str] = {"none": "off", "minimal": "low", "xhigh": "high"}
_EFFORT_LEVELS: frozenset[str] = frozenset({"off", "low", "medium", "high"})


def _mapping(value: object, context: str) -> Mapping[str, object]:
    """Сужает JSON-объект до ``Mapping[str, object]`` либо даёт HTTP 400."""
    if not isinstance(value, Mapping):
        raise GoProRequestError(_BAD_REQUEST, f"{context}: нужен JSON-объект")
    return cast("Mapping[str, object]", value)


def _text(value: object, context: str) -> str:
    """Требует непустую строку (модель, имена инструментов, state id)."""
    if not isinstance(value, str) or not value.strip():
        raise GoProRequestError(_BAD_REQUEST, f"{context}: нужна непустая строка")
    return value


def _number(value: object, context: str) -> float:
    """Проверяет тип и конечность числа; диапазоны валидирует upstream GoPro."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GoProRequestError(_BAD_REQUEST, f"{context}: ожидалось число")
    number = float(value)
    if not math.isfinite(number):
        raise GoProRequestError(_BAD_REQUEST, f"{context}: число не конечно")
    return number


def _max_tokens(
    body: Mapping[str, object], catalog_max_tokens: int, limits: GoProLimits
) -> int:
    """Приоритет max_completion_tokens, null пропускается, потолок из каталога."""
    if catalog_max_tokens <= int():
        raise ValueError("gopro_codec_options: catalog_max_tokens должен быть > 0")
    raw: object = None
    field = "max_tokens"
    for key in ("max_completion_tokens", "max_tokens"):
        value = body.get(key)
        if value is not None:
            raw = value
            field = key
            break
    if raw is None:
        return min(limits.default_max_tokens, catalog_max_tokens)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= int():
        raise GoProRequestError(
            _BAD_REQUEST, f"{field}: нужно целое число больше нуля"
        )
    return min(raw, catalog_max_tokens)


def _reasoning_effort(body: Mapping[str, object]) -> str | None:
    """Маппит reasoning_effort / reasoning.effort в off|low|medium|high."""
    raw = body.get("reasoning_effort")
    if raw is None:
        reasoning = body.get("reasoning")
        if reasoning is not None:
            raw = _mapping(reasoning, "reasoning").get("effort")
    if raw is None:
        return thinking_disabled_effort(body)
    if not isinstance(raw, str) or not raw.strip():
        raise GoProRequestError(
            _BAD_REQUEST, "reasoning_effort: нужна непустая строка"
        )
    value = raw.strip().lower()
    canonical = _EFFORT_ALIASES.get(value, value)
    if canonical not in _EFFORT_LEVELS:
        raise GoProRequestError(
            _BAD_REQUEST,
            "reasoning_effort: поддержаны off|low|medium|high"
            + " (алиасы none|minimal|xhigh)",
        )
    return canonical


def _model_options(body: Mapping[str, object], max_tokens: int) -> dict[str, object]:
    """Собирает model_options: max_tokens, сэмплирование и reasoning_effort."""
    options: dict[str, object] = {"max_tokens": max_tokens}
    for key in _SAMPLING_KEYS:
        value = body.get(key)
        if value is not None:
            options[key] = _number(value, key)
    effort = _reasoning_effort(body)
    if effort is not None:
        options["reasoning"] = {"effort": effort}
    return options


def _tool_entry(item: object, context: str) -> dict[str, object]:
    """Нормализует один элемент ``tools[]`` в плоский дескриптор GoPro."""
    tool = _mapping(item, context)
    kind = tool.get("type")
    if kind is not None and kind != "function":
        raise GoProRequestError(_BAD_REQUEST, f"{context}: поддержан только type=function")
    descriptor = _mapping(tool["function"], f"{context}.function") if "function" in tool else tool
    entry: dict[str, object] = {"name": _text(descriptor.get("name"), f"{context}.name")}
    description = descriptor.get("description")
    if isinstance(description, str) and description:
        entry["description"] = description
    parameters = descriptor.get("parameters")
    if parameters is not None:
        entry["parameters"] = dict(_mapping(parameters, f"{context}.parameters"))
    return entry


def _tools(body: Mapping[str, object]) -> list[dict[str, object]] | None:
    """Оборачивает спецификации функций в контейнер GoPro v2."""
    raw = body.get("tools")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise GoProRequestError(_BAD_REQUEST, "tools: нужен JSON-массив")
    tools = [_tool_entry(item, f"tools[{i}]") for i, item in enumerate(cast("list[object]", raw))]
    return [{"functions": {"specifications": tools}}] if tools else None


def _tool_policy(
    body: Mapping[str, object],
) -> tuple[list[dict[str, object]] | None, dict[str, object] | None]:
    """Возвращает (tools, tool_config) с учётом OpenAI ``tool_choice``."""
    choice = body.get("tool_choice")
    if choice == "none":
        return None, None
    tools = _tools(body)
    policy: dict[str, object] | None = {"mode": "auto"} if tools else None
    if choice == "required" or isinstance(choice, Mapping):
        if tools is None:
            raise GoProRequestError(_BAD_REQUEST, "tool_choice: нужны tools")
        policy = {"mode": "forced"}
        if isinstance(choice, Mapping):
            selected = _mapping(choice, "tool_choice")
            if selected.get("type") not in (None, "function"):
                raise GoProRequestError(_BAD_REQUEST, "tool_choice: нужен type=function")
            function = _mapping(selected.get("function"), "tool_choice.function")
            policy["function_name"] = _text(function.get("name"), "tool_choice.function.name")
    elif choice is not None and choice != "auto":
        raise GoProRequestError(_BAD_REQUEST, "tool_choice: неверный выбор инструмента")
    config = body.get("tool_config")
    return tools, dict(_mapping(config, "tool_config")) if config is not None else policy


def _response_format(body: Mapping[str, object]) -> dict[str, object] | None:
    """Пропускает response_format с проверкой поддерживаемого type."""
    raw = body.get("response_format")
    if raw is None:
        return None
    schema = _mapping(raw, "response_format")
    if schema.get("type") not in ("text", "json_object", "json_schema"):
        raise GoProRequestError(
            _BAD_REQUEST,
            "response_format: поддержаны text|json_object|json_schema",
        )
    return dict(schema)


def _state_id(body: Mapping[str, object]) -> str | None:
    """Возвращает tools_state_id (алиас tool_state_id) либо None."""
    for key in ("tools_state_id", "tool_state_id"):
        value = body.get(key)
        if value is not None:
            return _text(value, key)
    return None


def _guard_prompt_chars(
    history: list[dict[str, object]],
    tools: list[dict[str, object]] | None,
    safe_input_tokens: int,
    limits: GoProLimits,
) -> None:
    """Приблизительный посимвольный предохранитель по калибровке живого PoC."""
    if safe_input_tokens <= int():
        raise ValueError("gopro_codec_options: safe_input_tokens должен быть > 0")
    measured: dict[str, object] = {"messages": history}
    if tools is not None:
        measured["tools"] = tools
    total_chars = len(
        json.dumps(measured, ensure_ascii=False, sort_keys=True, separators=_SEPARATORS)
    )
    max_chars = safe_input_tokens * limits.poc_prompt_chars // limits.poc_prompt_tokens
    if total_chars > max_chars:
        estimated = math.ceil(total_chars * limits.poc_prompt_tokens / limits.poc_prompt_chars)
        raise GoProRequestError(
            _BAD_REQUEST,
            f"messages: оценка {estimated} токенов превышает бюджет"
            + f" {safe_input_tokens} (символов {total_chars} > {max_chars})",
            code="context_length_exceeded",
        )


def _attach_optional(
    request: dict[str, object],
    openai_body: Mapping[str, object],
    tools: list[dict[str, object]] | None,
    tool_config: dict[str, object] | None,
) -> None:
    """Добавляет опциональные allowlist-поля в тело запроса GoPro v2."""
    if tools is not None:
        request["tools"] = tools
    if tool_config is not None:
        request["tool_config"] = tool_config
    state_id = _state_id(openai_body)
    if state_id is not None:
        request["tools_state_id"] = state_id
    response_format = _response_format(openai_body)
    if response_format is not None:
        request["response_format"] = response_format


def build_gopro_request(
    openai_body: Mapping[str, object],
    upstream_model: str,
    catalog_max_tokens: int,
    limits: GoProLimits,
    *,
    safe_input_tokens: int,
) -> bytes:
    """Собирает тело GoPro v2 и проверяет посимвольный и байтовый лимиты."""
    model = _text(upstream_model, "upstream_model")
    history = convert_messages(openai_body.get("messages"))
    tools, tool_config = _tool_policy(openai_body)
    _guard_prompt_chars(history, tools, safe_input_tokens, limits)
    max_tokens = _max_tokens(openai_body, catalog_max_tokens, limits)
    request: dict[str, object] = {
        "model": model,
        "messages": history,
        "stream": True,
        "model_options": _model_options(openai_body, max_tokens),
    }
    _attach_optional(request, openai_body, tools, tool_config)
    payload = json.dumps(
        request, ensure_ascii=False, sort_keys=True, separators=_SEPARATORS
    ).encode("utf-8")
    if len(payload) > limits.max_body_bytes:
        raise GoProRequestError(
            _PAYLOAD_TOO_LARGE,
            f"body: {len(payload)} байт превышает лимит {limits.max_body_bytes}",
            code="request_too_large",
        )
    return payload
def resolve_gopro_model(
    catalog: Mapping[str, object], backend_id: str, target: str
) -> Mapping[str, object]:
    """Разрешает запись модели и маршрут адаптера по canonical id или upstream_model."""
    raw = catalog.get("models")
    if isinstance(raw, (list, tuple)):
        items = [
            (str(cast("Mapping[str, object]", m).get("id") or ""), cast("Mapping[str, object]", m))
            for m in cast("list[object] | tuple[object, ...]", raw) if isinstance(m, Mapping)
        ]
    elif isinstance(raw, Mapping):
        items = [
            (str(k), cast("Mapping[str, object]", v))
            for k, v in cast("Mapping[object, object]", raw).items() if isinstance(v, Mapping)
        ]
    else:
        raise ValueError("gopro_mapping_required")
    for by_id in (True, False):
        for cid, model in items:
            routing = model.get("routing")
            routes = cast("Mapping[str, object]", routing).get("routes") if isinstance(routing, Mapping) else None
            seq = cast("list[object] | tuple[object, ...]", routes) if isinstance(routes, (list, tuple)) else ()
            route = next(
                (cast("Mapping[str, object]", e) for e in seq if isinstance(e, Mapping) and cast("Mapping[str, object]", e).get("backend") == backend_id),
                None,
            )
            eff_id = cid or str(model.get("id") or "")
            merged = {**model, **route, "id": eff_id} if route is not None else ({**model, "id": eff_id} if model.get("backend") == backend_id else None)
            if merged is not None and ((eff_id == target) if by_id else (merged.get("upstream_model") == target)):
                return merged
    raise GoProRequestError(_BAD_REQUEST, "gopro_model_unavailable")
