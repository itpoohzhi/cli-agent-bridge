"""Кодек истории OpenAI Chat Completions -> GoPro v2 (чистый модуль, без I/O).

Канонизация (AD-005/AD-008):
* ``developer`` -> ``system``; роли ``system``/``user`` сохраняются;
* перед ассистентским сообщением с ``reasoning_content`` добавляется отдельное
  сообщение ``{"role": "reasoning", "content": [{"text": ...}]}``;
* ``tool_calls[]`` -> ``function_call{id, name, arguments}``, где ``arguments``
  всегда dict (невалидный JSON даёт HTTP 400);
* ``role="tool"`` -> ``function_result{id, name, result}``; имя восстанавливается по
  ``tool_call_id`` из ранее встреченных вызовов ассистента, ``result`` всегда
  является валидной JSON-строкой.

Эксплуатационных числовых констант нет (Gate 15/16): HTTP-статусы берутся из
``http.HTTPStatus``, нулевая граница получается вызовом ``int()``. Тексты
ошибок не содержат фрагментов клиентского payload и секретов.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from http import HTTPStatus
from typing import cast

__all__ = ["GoProRequestError", "convert_messages"]

_BAD_REQUEST: int = int(HTTPStatus.BAD_REQUEST)
_SEPARATORS: tuple[str, str] = (",", ":")


class GoProRequestError(Exception):
    """Структурированная ошибка запроса: HTTP-статус, сообщение и код OpenAI."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        code: str = "invalid_request_error",
    ) -> None:
        """Сохраняет статус и безопасное сообщение (без секретов и тел ответа)."""
        super().__init__(message)
        self.status: int = status
        self.message: str = message
        self.code: str = code


def _mapping(value: object, context: str) -> Mapping[str, object]:
    """Сужает JSON-объект до ``Mapping[str, object]`` либо даёт HTTP 400."""
    if not isinstance(value, Mapping):
        raise GoProRequestError(_BAD_REQUEST, f"{context}: нужен JSON-объект")
    return cast("Mapping[str, object]", value)


def _sequence(value: object, context: str) -> list[object]:
    """Сужает JSON-массив до ``list[object]`` либо даёт HTTP 400."""
    if not isinstance(value, list):
        raise GoProRequestError(_BAD_REQUEST, f"{context}: нужен JSON-массив")
    return cast("list[object]", value)


def _text(value: object, context: str) -> str:
    """Требует непустую строку (роли, имена инструментов, идентификаторы)."""
    if not isinstance(value, str) or not value.strip():
        raise GoProRequestError(_BAD_REQUEST, f"{context}: нужна непустая строка")
    return value


def _content_text(content: object, context: str) -> str:
    """Сводит content к строке: строка либо массив текстовых частей OpenAI."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in cast("list[object]", content):
            part = _mapping(item, context)
            if part.get("type") != "text":
                raise GoProRequestError(
                    _BAD_REQUEST,
                    f"{context}: поддержаны только текстовые части content",
                )
            parts.append(_text(part.get("text"), context))
        return "".join(parts)
    raise GoProRequestError(_BAD_REQUEST, f"{context}: неверный тип content")


def _arguments(raw: object, context: str) -> dict[str, object]:
    """Парсит аргументы вызова инструмента в dict (невалидный JSON -> 400)."""
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(cast("Mapping[str, object]", raw))
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = cast("object", json.loads(text))
        except ValueError:
            # Текст ошибки JSON не пробрасываем: он может содержать payload.
            raise GoProRequestError(
                _BAD_REQUEST, f"{context}: аргументы не являются JSON"
            ) from None
        if not isinstance(parsed, Mapping):
            raise GoProRequestError(
                _BAD_REQUEST, f"{context}: аргументы должны быть JSON-объектом"
            )
        return dict(cast("Mapping[str, object]", parsed))
    raise GoProRequestError(_BAD_REQUEST, f"{context}: неверный тип аргументов")


def _json_result(text: str) -> str:
    """Возвращает результат инструмента как JSON-строку (всегда валидный JSON).

    Уже валидный JSON передаётся компактно, обычный текст кодируется
    ``json.dumps`` — upstream в обоих случаях получает JSON-документ.
    """
    stripped = text.strip()
    if not stripped:
        return json.dumps(text, ensure_ascii=False)
    try:
        parsed = cast("object", json.loads(stripped))
    except ValueError:
        return json.dumps(text, ensure_ascii=False)
    return json.dumps(parsed, ensure_ascii=False, separators=_SEPARATORS)


def _tool_result(
    message: Mapping[str, object],
    tool_names: Mapping[str, str],
    context: str,
) -> dict[str, object]:
    """Собирает ``function_result`` для роли ``tool`` по ``tool_call_id``."""
    call_id = _text(message.get("tool_call_id"), f"{context}.tool_call_id")
    name = tool_names.get(call_id)
    if name is None:
        raise GoProRequestError(
            _BAD_REQUEST, f"{context}: tool_call_id не найден среди вызовов"
        )
    result = _json_result(_content_text(message.get("content"), context))
    return {
        "role": "tool",
        "content": [{"function_result": {"id": call_id, "name": name, "result": result}}],
    }


def _content_blocks(text: str) -> list[dict[str, str]]:
    """Кодирует текст сообщения в блочный формат ``content`` GoPro v2."""
    return [{"type": "text", "text": text}]


def _assistant_call(
    item: object, tool_names: dict[str, str], call_context: str
) -> dict[str, object]:
    """Собирает контент-блок вызова функции ассистента."""
    call = _mapping(item, call_context)
    kind = call.get("type")
    if kind is not None and kind != "function":
        raise GoProRequestError(
            _BAD_REQUEST, f"{call_context}: поддержан только type=function"
        )
    function = _mapping(call.get("function"), f"{call_context}.function")
    call_id = _text(call.get("id"), f"{call_context}.id")
    name = _text(function.get("name"), f"{call_context}.function.name")
    tool_names[call_id] = name
    args = _arguments(function.get("arguments"), f"{call_context}.function.arguments")
    return {"function_call": {"id": call_id, "name": name, "arguments": args}}


def _assistant(
    message: Mapping[str, object],
    tool_names: dict[str, str],
    context: str,
) -> list[dict[str, object]]:
    """Разворачивает ход ассистента: reasoning + текст + вызовы инструментов."""
    result: list[dict[str, object]] = []
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        result.append({"role": "reasoning", "content": [{"text": reasoning}]})
    text = _content_text(message.get("content"), f"{context}.content")
    raw_calls = message.get("tool_calls")
    calls = _sequence(raw_calls, f"{context}.tool_calls") if raw_calls is not None else []
    if not calls:
        result.append({"role": "assistant", "content": _content_blocks(text)})
        return result
    content: list[dict[str, object]] = []
    if text:
        content.append({"type": "text", "text": text})
    for position, item in enumerate(calls):
        content.append(_assistant_call(item, tool_names, f"{context}.tool_calls[{position}]"))
    result.append({"role": "assistant", "content": content})
    return result


def convert_messages(messages: object) -> list[dict[str, object]]:
    """Канонизирует историю OpenAI в последовательность сообщений GoPro v2."""
    items = _sequence(messages, "messages")
    if not items:
        raise GoProRequestError(_BAD_REQUEST, "messages: история пуста")
    tool_names: dict[str, str] = {}
    converted: list[dict[str, object]] = []
    for index, item in enumerate(items):
        context = f"messages[{index}]"
        message = _mapping(item, context)
        role = _text(message.get("role"), f"{context}.role")
        if role == "tool":
            converted.append(_tool_result(message, tool_names, context))
        elif role == "assistant":
            converted.extend(_assistant(message, tool_names, context))
        elif role in ("system", "developer", "user"):
            canonical = "system" if role == "developer" else role
            converted.append(
                {
                    "role": canonical,
                    "content": _content_blocks(
                        _content_text(message.get("content"), f"{context}.content")
                    ),
                }
            )
        else:
            raise GoProRequestError(
                _BAD_REQUEST,
                f"{context}: поддержаны system|developer|user|assistant|tool",
            )
    return converted
