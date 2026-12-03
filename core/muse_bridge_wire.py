"""Muse bridge wire helpers: canonical tools ordering and usage provenance.

Вынесено из bridges/muse-bridge/server.py (AD-002): детерминированный порядок
ключей tools (стабильный префикс для кэша апстрима) и явный источник usage.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

UsageSource = Literal["upstream", "mixed", "estimate"]


@dataclass(frozen=True)
class ResolvedUsage:
    """Итоговые счётчики токенов и происхождение значений."""

    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    upstream_prompt: int
    usage_source: UsageSource


def _canonical_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """Копия tool с рекурсивно отсортированными ключами; иначе поверхностная копия."""
    try:
        return json.loads(json.dumps(tool, sort_keys=True))
    except (TypeError, ValueError, RecursionError):
        return dict(tool)


def canonical_tools(raw: Any) -> list[dict[str, Any]]:
    """Только dict-элементы tools; ключи отсортированы рекурсивно, порядок списка сохранён.

    Вход не мутируется, повторный вызов даёт тот же результат. Несериализуемый
    в JSON tool возвращается поверхностной копией без пересортировки.
    """
    if not isinstance(raw, list):
        return []
    return [_canonical_tool(t) for t in raw if isinstance(t, dict)]


def _to_int(value: Any) -> int:
    """int() с нулём вместо ошибки приведения."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _pick(ru: dict[str, Any], camel: str, snake: str) -> int:
    """Первое истинное из camelCase/snake_case полей апстрима, приведённое к int."""
    return _to_int(ru.get(camel) or ru.get(snake) or 0)


def _source(real_count: int) -> UsageSource:
    if real_count >= 2:
        return "upstream"
    return "mixed" if real_count == 1 else "estimate"


def resolve_usage(upstream: Any, prompt_est: int, completion_est: int) -> ResolvedUsage:
    """Свести usage апстрима и оценки в ResolvedUsage.

    Каждый счётчик берётся из апстрима, только если он > 0, иначе — оценка.
    reasoning_tokens < 0 -> 0. upstream_prompt > 0 только при реальных
    prompt-токенах апстрима (условие для кэш-метрики).
    """
    ru: dict[str, Any] = upstream if isinstance(upstream, dict) else {}
    ru_prompt = _pick(ru, "promptTokens", "prompt_tokens")
    ru_output = _pick(ru, "outputTokens", "output_tokens")
    reasoning = max(_pick(ru, "reasoningTokens", "reasoning_tokens"), 0)
    prompt_real = ru_prompt > 0
    output_real = ru_output > 0
    return ResolvedUsage(
        prompt_tokens=ru_prompt if prompt_real else prompt_est,
        completion_tokens=ru_output if output_real else completion_est,
        reasoning_tokens=reasoning,
        upstream_prompt=ru_prompt if prompt_real else 0,
        usage_source=_source(int(prompt_real) + int(output_real)),
    )
