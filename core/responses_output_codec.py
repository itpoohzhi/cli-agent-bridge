"""Чистые общие преобразования метаданных и JSON-ответов Responses."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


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
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[dict[str, Any]] = []
    for item in doc.get("output", []):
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
                for part in item.get("content", [])
                if part.get("type") == "output_text"
                and isinstance(part.get("text"), str)
            )
        elif kind == "reasoning":
            reasoning.extend(
                part["text"]
                for part in item.get("summary", []) + item.get("content", [])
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
