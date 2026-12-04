"""Кодек ответа GoPro v2: одиночный chat.completion и агрегатор SSE.

Чистый модуль: одиночный ответ и поток идут через один накопитель (единые
tool_calls/reasoning/usage), цензура fail-closed 502, лимит байтов — из SSOT.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, cast, final

from core.gopro_errors import (
    GoProUpstreamError,
    is_censor_marker,
    map_upstream_status,
    response_body_too_large,
    upstream_invalid_response,
    upstream_response_filter,
)
from core.gopro_limits import GoProLimits
from core.gopro_usage import normalize_gopro_usage

__all__ = [
    "StreamResponseAggregator",
    "build_nonstream_completion",
    "normalize_gopro_usage",
]

_ID_PREFIX: Final[str] = "chatcmpl-"
_FINISH_STOP: Final[str] = "stop"
_FINISH_TOOL_CALLS: Final[str] = "tool_calls"


def _as_mapping(value: object) -> Mapping[str, object] | None:
    """Сужает значение до mapping без промежуточных Unknown."""
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    return None


def _as_list(value: object) -> list[object]:
    """Сужает значение до списка (не-список даёт пустой список)."""
    if isinstance(value, list):
        return cast("list[object]", value)
    return []


def _text(value: object) -> str:
    """Строка либо пустая строка (без Unknown/Any)."""
    return value if isinstance(value, str) else ""


def _int(value: object) -> int | None:
    """Целое число (bool запрещён) либо None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _arguments_text(value: object) -> str:
    """Единая сериализация аргументов tool call: всегда строка JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _tool_call(call_id: str, name: str, arguments: str) -> dict[str, object]:
    """Канонический tool_call OpenAI."""
    function: dict[str, object] = {"name": name, "arguments": arguments}
    return {"id": call_id, "type": "function", "function": function}


def _assistant_message(
    content: str, reasoning: str, tool_calls: list[object], state_id: str
) -> dict[str, object]:
    """Сообщение ассистента: content всегда строка (пустая при обрыве length)."""
    message: dict[str, object] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    if tool_calls:
        message["tool_calls"] = tool_calls
    if state_id:
        message["tools_state_id"] = state_id
    return message


def _guard_censor(reason: str) -> None:
    """Fail-closed: маркер цензуры превращается в HTTP 502, а не в текст."""
    if is_censor_marker(reason):
        raise GoProUpstreamError(upstream_response_filter(reason))


def _error_event(error: Mapping[str, object]) -> GoProUpstreamError:
    """Кадр error апстрима -> маппинг HTTP/OpenAI (цензура fail-closed)."""
    code = _text(error.get("code"))
    if is_censor_marker(code):
        return GoProUpstreamError(upstream_response_filter(code))
    detail = _text(error.get("message")) or code
    status = _int(error.get("status"))
    if status is None:
        return GoProUpstreamError(upstream_invalid_response(detail))
    return GoProUpstreamError(map_upstream_status(status, detail=detail))


@dataclass(slots=True)
class _ToolBuffer:
    """Накопитель фрагментов одного tool_call стрима."""

    call_id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


@final
class StreamResponseAggregator:
    """Собирает OpenAI SSE-кадры GoPro в один chat.completion (AD-004).

    Байты считаются инкрементально на каждый кадр: либо фактические
    wire-байты, либо детерминированная сериализация кадра. Превышение
    ``max_response_bytes`` из SSOT и маркеры цензуры обрывают сборку.
    """

    def __init__(
        self, canonical_model: str, limits: GoProLimits | None = None,
        *, request_id: str = "",
    ) -> None:
        self._model: str = canonical_model
        self._limits: GoProLimits | None = limits
        self._request_id: str = request_id
        self._content: list[str] = []
        self._reasoning: list[str] = []
        self._tools: dict[int, _ToolBuffer] = {}
        self._finish_reason: str = ""
        self._usage: dict[str, object] | None = None
        self._upstream_id: str = ""
        self._created: int = int()
        self._state_id: str = ""
        self._observed_bytes: int = int()
        self._seen_choice: bool = False

    @property
    def observed_bytes(self) -> int:
        """Суммарные учтённые байты ответа апстрима."""
        return self._observed_bytes

    def feed(
        self, event: Mapping[str, object], *, wire_bytes: int | None = None
    ) -> None:
        """Принимает один распарсенный SSE-кадр (или одиночный ответ)."""
        self._account(event, wire_bytes)
        error = _as_mapping(event.get("error"))
        if error is not None:
            raise _error_event(error)
        self._upstream_id = self._upstream_id or _text(event.get("id"))
        created = _int(event.get("created"))
        if created is not None:
            self._created = created
        self._state_id = _text(event.get("tools_state_id")).strip() or _text(event.get("tool_state_id")).strip() or self._state_id
        raw_usage = _as_mapping(event.get("usage"))
        if raw_usage is not None:
            usage = (
                dict(raw_usage) if _text(event.get("object")) == "chat.completion.chunk"
                else normalize_gopro_usage(raw_usage)
            )
            if usage is not None:
                self._usage = usage
        finish = _text(event.get("finish_reason"))
        if finish:
            self._set_finish(finish)
        for item in _as_list(event.get("choices")):
            choice = _as_mapping(item)
            if choice is not None:
                self._seen_choice = True
                self._consume_choice(choice)

    def _build_completion(
        self, message: dict[str, object], finish_reason: str
    ) -> dict[str, object]:
        """Единая сборка chat.completion для non-stream и агрегированного стрима."""
        choice: dict[str, object] = {
            "index": int(), "message": message,
            "finish_reason": finish_reason, "logprobs": None,
        }
        completion: dict[str, object] = {
            "id": self._upstream_id or (_ID_PREFIX + (self._request_id or self._model)),
            "object": "chat.completion",
            "created": self._created,
            "model": self._model,
            "choices": [choice],
        }
        if self._usage is not None:
            completion["usage"] = self._usage
        if self._state_id:
            completion["tools_state_id"] = self._state_id
        return completion

    def finish(self) -> dict[str, object]:
        """Отдаёт единый chat.completion (content — строка даже при length)."""
        _guard_censor(self._finish_reason)
        if not self._seen_choice:
            raise GoProUpstreamError(upstream_invalid_response("no choices upstream"))
        tool_calls: list[object] = []
        for key in sorted(self._tools):
            buffer = self._tools[key]
            tool_calls.append(
                _tool_call(
                    buffer.call_id or ("call_" + str(key)),
                    buffer.name,
                    "".join(buffer.arguments),
                )
            )
        content = "".join(self._content)
        reasoning = "".join(self._reasoning)
        # Обрыв по длине в reasoning: content='', reasoning_content сохранён.
        reason = self._finish_reason or (
            _FINISH_TOOL_CALLS if tool_calls else _FINISH_STOP
        )
        message = _assistant_message(content, reasoning, tool_calls, self._state_id)
        return self._build_completion(message, reason)

    def _account(self, event: Mapping[str, object], wire_bytes: int | None) -> None:
        """Инкрементальный учёт байтов и fail-closed контроль лимита SSOT."""
        if wire_bytes is None:
            wire_bytes = len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
        if wire_bytes > int():
            self._observed_bytes += wire_bytes
        limits = self._limits
        if limits is not None and self._observed_bytes > limits.max_response_bytes:
            raise GoProUpstreamError(
                response_body_too_large(self._observed_bytes, limits.max_response_bytes)
            )

    def _set_finish(self, reason: str) -> None:
        """Фиксирует finish_reason с fail-closed проверкой цензуры."""
        _guard_censor(reason)
        self._finish_reason = _FINISH_TOOL_CALLS if reason == "function_call" else reason

    def _consume_choice(self, choice: Mapping[str, object]) -> None:
        """Обрабатывает delta стрима (или message одиночного ответа)."""
        delta = _as_mapping(choice.get("delta"))
        if delta is None:
            delta = _as_mapping(choice.get("message"))
        finish = _text(choice.get("finish_reason"))
        if finish:
            self._set_finish(finish)
        if delta is None:
            return
        _guard_censor(_text(delta.get("finish_reason")))
        content = _text(delta.get("content"))
        if content:
            self._content.append(content)
        reasoning = _text(delta.get("reasoning_content"))
        if reasoning:
            self._reasoning.append(reasoning)
        self._state_id = _text(delta.get("tools_state_id")).strip() or _text(delta.get("tool_state_id")).strip() or self._state_id
        self._consume_tools(delta.get("tool_calls"))

    def _consume_tools(self, raw: object) -> None:
        """Склеивает фрагменты tool_calls по index (порядок сохраняется)."""
        for position, item in enumerate(_as_list(raw)):
            call = _as_mapping(item)
            if call is None:
                continue
            index = _int(call.get("index"))
            key = index if index is not None else position
            buffer = self._tools.get(key)
            if buffer is None:
                buffer = _ToolBuffer()
                self._tools[key] = buffer
            buffer.call_id = _text(call.get("id")) or buffer.call_id
            function = _as_mapping(call.get("function")) or call
            buffer.name = _text(function.get("name")) or buffer.name
            fragment = _arguments_text(function.get("arguments"))
            if fragment:
                buffer.arguments.append(fragment)


def build_nonstream_completion(
    gopro_payload: object, canonical_model: str, *,
    limits: GoProLimits | None = None, request_id: str = "",
) -> dict[str, object]:
    """Канонический chat.completion из одиночного ответа GoPro v2."""
    payload = _as_mapping(gopro_payload)
    if payload is None:
        raise GoProUpstreamError(upstream_invalid_response("payload is not an object"))
    codec = StreamResponseAggregator(canonical_model, limits, request_id=request_id)
    codec.feed(payload)
    return codec.finish()
