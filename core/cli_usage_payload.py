"""Чистый парсер usage-payload прямых CLI: claude/agy/codex/opencode/flat JSON и NDJSON.

BND-003: только json/math/typing, без env/FS/process/network. Последнее валидное
usage-событие выигрывает; `None`, если токенов нет. `core.cli_usage_sink` сохраняет
compatibility re-export `parse_cli_usage_payload` (AD-004).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any, Final

CLI_USAGE_ALLOWLIST: Final[tuple[str, ...]] = (
    "ts", "request_id", "model", "subagent_id", "subagent_role", "route", "backend_id",
    "transport_kind", "stream", "http_status", "elapsed_ms", "prompt_tokens",
    "completion_tokens", "total_tokens", "cached_tokens", "cache_creation_tokens",
    "reasoning_tokens", "usage_present", "usage_missing_reason",
)


def _num(src: Mapping[str, Any], key: str) -> int:
    """Неотрицательное целое из словаря (`bool`, нечисла, NaN/Infinity и мусор -> 0)."""
    val = src.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    if isinstance(val, float) and not math.isfinite(val):
        return 0
    return max(int(val), 0)


def _anthropic_usage(u: Mapping[str, Any]) -> dict[str, Any]:
    """Anthropic/claude `result`: `input_tokens` без кэша -> prompt = input + cache_read + cache_creation."""
    inp, out = _num(u, "input_tokens"), _num(u, "output_tokens")
    read, create = _num(u, "cache_read_input_tokens"), _num(u, "cache_creation_input_tokens")
    return {
        "prompt_tokens": inp + read + create, "completion_tokens": out,
        "total_tokens": 0, "cached_tokens": read, "cache_creation_tokens": create,
        "reasoning_tokens": 0,
    }


def _openai_usage(u: Mapping[str, Any]) -> dict[str, Any]:
    """OpenAI/`UsageReport`/codex `turn.completed`: `prompt_tokens`/`input_tokens` уже включают кэш."""
    det = u.get("prompt_tokens_details")
    cdet = u.get("completion_tokens_details")
    det = det if isinstance(det, Mapping) else {}
    cdet = cdet if isinstance(cdet, Mapping) else {}
    prompt = _num(u, "prompt_tokens") or _num(u, "input_tokens")
    cached = _num(u, "cached_tokens") or _num(u, "cached_input_tokens") or _num(det, "cached_tokens")
    reasoning = (
        _num(u, "reasoning_tokens") or _num(u, "reasoning_output_tokens") or _num(cdet, "reasoning_tokens")
    )
    return {
        "prompt_tokens": prompt,
        "completion_tokens": _num(u, "completion_tokens") or _num(u, "output_tokens"),
        "total_tokens": _num(u, "total_tokens"),
        "cached_tokens": cached, "cache_creation_tokens": _num(u, "cache_creation_tokens"),
        "reasoning_tokens": reasoning,
    }


def _gemini_usage(u: Mapping[str, Any]) -> dict[str, Any]:
    """Gemini/agy `usageMetadata`: promptTokenCount включает кэш; thoughts входят в output/reasoning."""
    thoughts = _num(u, "thoughtsTokenCount")
    return {
        "prompt_tokens": _num(u, "promptTokenCount"),
        "completion_tokens": _num(u, "candidatesTokenCount") + thoughts,
        "total_tokens": _num(u, "totalTokenCount"),
        "cached_tokens": _num(u, "cachedContentTokenCount"),
        "cache_creation_tokens": 0,
        "reasoning_tokens": thoughts,
    }


def _opencode_usage(u: Mapping[str, Any]) -> dict[str, Any]:
    """OpenCode `step_finish` `part.tokens`: input включает cache.read; cache.write -> cache_creation."""
    cache = u.get("cache")
    cache = cache if isinstance(cache, Mapping) else {}
    return {
        "prompt_tokens": _num(u, "input"),
        "completion_tokens": _num(u, "output"),
        "total_tokens": _num(u, "total"),
        "cached_tokens": _num(cache, "read"),
        "cache_creation_tokens": _num(cache, "write"),
        "reasoning_tokens": _num(u, "reasoning"),
    }


def _normalize_usage(u: Mapping[str, Any]) -> dict[str, Any] | None:
    """Свести usage-словарь любого вендора к каноническим полям; `None`, если токенов нет."""
    if "promptTokenCount" in u or "candidatesTokenCount" in u:
        out = _gemini_usage(u)
    elif "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u:
        out = _anthropic_usage(u)
    elif "input" in u or "output" in u:
        out = _opencode_usage(u)
    else:
        out = _openai_usage(u)
    if not any(out.values()):
        return None
    if not out.get("total_tokens"):
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    out["usage_present"] = True
    return out


def _inner_usage(obj: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Вложенный usage: `usage`, `usageMetadata`, `part.tokens` (opencode) или обёртка `result` (agy)."""
    for key in ("usage", "usageMetadata"):
        inner = obj.get(key)
        if isinstance(inner, Mapping):
            return inner
    part = obj.get("part")
    if isinstance(part, Mapping):
        tokens = part.get("tokens")
        if isinstance(tokens, Mapping):
            return tokens
    result = obj.get("result")
    if isinstance(result, Mapping):
        for key in ("usage", "usageMetadata"):
            inner = result.get(key)
            if isinstance(inner, Mapping):
                return inner
        return result
    return None


def _copy_metadata(result: dict[str, Any], obj: Mapping[str, Any]) -> None:
    """Скопировать скалярные allowlist-поля верхнего уровня (model, request_id, ...) и duration_ms."""
    for key in CLI_USAGE_ALLOWLIST:
        if key not in result and key in obj and not isinstance(obj[key], (dict, list)):
            result[key] = obj[key]
    duration = obj.get("duration_ms")
    if "elapsed_ms" not in result and isinstance(duration, (int, float)) and not isinstance(duration, bool):
        result["elapsed_ms"] = duration


def _from_object(obj: Mapping[str, Any]) -> dict[str, Any] | None:
    """Один JSON-объект: вложенный usage любого вендора либо плоский usage; `None`, если токенов нет."""
    inner = _inner_usage(obj)
    result = _normalize_usage(inner if inner is not None else obj)
    if result is None:
        return None
    _copy_metadata(result, obj)
    return result


def parse_cli_usage_payload(raw_text: str) -> dict[str, Any] | None:
    """Разобрать плоский JSON либо NDJSON (`claude -p stream-json`, `codex exec --json`, agy, opencode).

    Последнее валидное usage-событие выигрывает (`result` / `turn.completed` / `step_finish`);
    `None`, если usage нет.
    """
    text = raw_text.strip()
    candidates: list[Any] = []
    try:
        candidates.append(json.loads(text))
    except (ValueError, RecursionError):
        for line in text.splitlines():
            try:
                candidates.append(json.loads(line))
            except (ValueError, RecursionError):
                continue
    found: dict[str, Any] | None = None
    for obj in candidates:
        parsed = _from_object(obj) if isinstance(obj, Mapping) else None
        found = parsed or found
    return found
