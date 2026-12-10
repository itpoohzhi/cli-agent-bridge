"""Чистые общие преобразования метаданных и JSON-ответов Responses."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def validate_responses_item(item: Any) -> None:
    """Отклоняет неверную вложенную структуру до чтения полей элемента."""
    if not isinstance(item, Mapping):
        raise ValueError("Responses output item must be an object")
    for key in ("content", "summary"):
        parts = item.get(key)
        if parts is not None:
            if not isinstance(parts, list) or not all(
                isinstance(part, Mapping) for part in parts
            ):
                raise ValueError(f"Responses item {key} must be a list of objects")


def validate_responses_response(doc: Any) -> Mapping[str, Any]:
    """Проверяет контейнеры, общие для статического ответа и SSE-события."""
    if not isinstance(doc, Mapping):
        raise ValueError("Responses response must be an object")
    output = doc.get("output")
    if output is not None:
        if not isinstance(output, list):
            raise ValueError("Responses output must be a list")
        for item in output:
            validate_responses_item(item)
    if "incomplete_details" in doc and doc["incomplete_details"] is not None:
        if not isinstance(doc["incomplete_details"], Mapping):
            raise ValueError("Responses incomplete_details must be an object")
    return doc


def normalize_responses_usage(usage: Any) -> dict[str, Any]:
    """Сохраняет счётчики Responses в канонических Chat-полях."""
    if not isinstance(usage, Mapping):
        return {}
    raw_prompt, raw_completion = (
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
    )
    prompt = (
        raw_prompt
        if isinstance(raw_prompt, int) and not isinstance(raw_prompt, bool)
        else 0
    )
    completion = (
        raw_completion
        if isinstance(raw_completion, int) and not isinstance(raw_completion, bool)
        else 0
    )
    result = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": usage.get("total_tokens", prompt + completion),
    }
    for source, target, key in (
        ("input_tokens_details", "prompt_tokens_details", "cached_tokens"),
        ("output_tokens_details", "completion_tokens_details", "reasoning_tokens"),
    ):
        details = usage.get(source)
        if isinstance(details, Mapping) and key in details:
            result[target] = {key: details[key]}
    return result


def response_finish_reason(doc: Mapping[str, Any], has_calls: bool) -> str:
    """Единая терминальная семантика JSON и SSE."""
    if has_calls:
        return "tool_calls"
    details = doc.get("incomplete_details") or {}
    if doc.get("status") == "incomplete":
        return {"max_output_tokens": "length", "content_filter": "content_filter"}.get(
            str(details.get("reason")), "stop"
        )
    return "stop"


def responses_json_to_chat_completion(
    doc: Mapping[str, Any], default_model: str = ""
) -> dict[str, Any]:
    """Переводит статический Responses-ответ без I/O и изменения входа."""
    doc = validate_responses_response(doc)
    error = doc.get("error")
    if doc.get("status") in ("failed", "error") or error:
        failure_message = error.get("message") if isinstance(error, Mapping) else error
        raise ValueError(str(failure_message or "upstream Responses response failed"))
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    for item in doc.get("output") or []:
        kind = item.get("type")
        if kind == "function_call":
            calls.append(
                {
                    "id": item.get("call_id") or item.get("id") or f"call_{len(calls)}",
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", ""),
                    },
                }
            )
        elif kind == "message":
            texts.extend(
                part["text"]
                for part in item.get("content") or []
                if part.get("type") == "output_text"
                and isinstance(part.get("text"), str)
            )
        elif kind == "reasoning":
            reasoning.extend(
                part["text"]
                for part in (item.get("summary") or []) + (item.get("content") or [])
                if isinstance(part.get("text"), str)
            )
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(texts) or (None if calls else ""),
    }
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    result = {
        "id": doc.get("id", ""),
        "object": "chat.completion",
        "created": doc.get("created_at", 0),
        "model": doc.get("model") or default_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": response_finish_reason(doc, bool(calls)),
            }
        ],
    }
    if isinstance(doc.get("usage"), Mapping):
        result["usage"] = normalize_responses_usage(doc["usage"])
    return result


def responses_body_to_chat_completion(
    body: bytes, content_type: str, encoding: str, default_model: str = ""
) -> bytes:
    """Принимает только несжатый JSON; сырой Responses никогда не уходит в Chat."""
    if encoding.strip().lower() != "identity":
        raise ValueError("unsupported Responses Content-Encoding")
    media = content_type.partition(";")[0].strip().lower()
    if media != "application/json" and not (
        media.startswith("application/") and media.endswith("+json")
    ):
        raise ValueError("expected a JSON Responses Content-Type")
    result = responses_json_to_chat_completion(json.loads(body), default_model)
    return json.dumps(result, ensure_ascii=False).encode("utf-8")
