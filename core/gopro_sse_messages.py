"""Разбор массива ``messages[]`` из SSE-кадров GoPro v2 в дельту OpenAI."""
from __future__ import annotations

from collections.abc import Mapping
from typing import cast

__all__ = ["as_int", "as_list", "as_mapping", "as_text", "extract_messages_delta"]


def as_mapping(value: object) -> Mapping[str, object] | None:
    """Сужает JSON-объект до ``Mapping[str, object]`` либо ``None``."""
    return cast("Mapping[str, object]", value) if isinstance(value, Mapping) else None


def as_list(value: object) -> list[object]:
    """Сужает JSON-массив до ``list[object]`` либо пустого списка."""
    return cast("list[object]", value) if isinstance(value, list) else []


def as_text(value: object) -> str:
    """Возвращает строку либо пустую строку для иных типов."""
    return value if isinstance(value, str) else ""


def as_int(value: object) -> int | None:
    """Возвращает целое число (исключая ``bool``) либо ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _extract_content_text(content: object) -> str:
    """Извлекает текст из строки или массива контент-блоков ``[{"text": ...}]``."""
    if isinstance(content, str):
        return content
    return "".join(
        as_text(block.get("text"))
        for part in as_list(content)
        if (block := as_mapping(part)) is not None
    )


def extract_messages_delta(raw: object) -> dict[str, object] | None:
    """Преобразует GoPro v2 ``messages[]`` в плоскую OpenAI-дельту.

    Элементы с ``role == "reasoning"`` маппятся в ``reasoning_content``,
    остальные текстовые элементы — в ``content``. Поле ``role`` намеренно
    не выставляется, чтобы транскодер опубликовал ``"role": "assistant"``
    на первом непустом чанке.
    """
    if not isinstance(raw, list):
        return None
    delta: dict[str, object] = {}
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tools: list[object] = []
    for item in cast("list[object]", raw):
        if (msg := as_mapping(item)) is None:
            continue
        text = _extract_content_text(msg.get("content"))
        if text:
            target = reasoning_parts if as_text(msg.get("role")) == "reasoning" else content_parts
            target.append(text)
        tools.extend(as_list(msg.get("tool_calls")))
        if (call := as_mapping(msg.get("function_call"))) is not None:
            tools.append(call)
        if state_id := as_text(msg.get("tools_state_id")).strip():
            delta["tools_state_id"] = state_id
        if finish := as_text(msg.get("finish_reason")):
            delta["finish_reason"] = finish
    if content_parts:
        delta["content"] = "".join(content_parts)
    if reasoning_parts:
        delta["reasoning_content"] = "".join(reasoning_parts)
    if tools:
        delta["tool_calls"] = tools
    return delta
