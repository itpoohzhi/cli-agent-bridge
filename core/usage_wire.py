"""Нормализация cache-токенов для OpenAI-совместимого wire-контракта `usage`.

Чистый модуль (REQ-CACHE-001, AD-004): никакого I/O и логирования. Решение
о предупреждении при `inconsistent=True` принимает вызывающий слой.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeGuard, cast

from core.turn_usage import TurnUsage, UsageScope, UsageUpdate, normalize_usage_update

# Ключи cache-read токенов в usage апстримов (порядок = приоритет).
CACHE_READ_KEYS: tuple[str, ...] = (
    "prompt_cache_hit_tokens",
    "cacheReadTokens",
    "cache_read_tokens",
    "cache_read_input_tokens",
    "cachedTokens",
    "cached_tokens",
)

# Ключи cache-creation токенов (порядок = приоритет).
CACHE_CREATION_KEYS: tuple[str, ...] = (
    "cacheCreationTokens",
    "cache_creation_tokens",
    "cache_creation_input_tokens",
)


class NormalizedPromptTokens(int):
    """Маркер: `prompt_tokens` уже нормализован (кэш учтён); ведёт себя как `int` (AD-004)."""

    __slots__ = ()


def _is_count(value: object) -> TypeGuard[int]:
    """Целое счётное значение (>= 0); `bool` допустимым числом не является."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def normalize_prompt_cache_details(
    prompt_tokens: int | None,
    cache_read_tokens: int | None,
    cache_creation_tokens: int | None = None,
) -> tuple[dict[str, int] | None, bool]:
    """`prompt_tokens_details` для wire-`usage` и флаг несогласованности.

    Возвращает `(details, inconsistent)`:
    - `cache_read_tokens is None` или `prompt_tokens is None` — `(None, False)`;
      отсутствие данных кэша — не ошибка, ключ на wire не выдаётся;
    - не-`int` (включая `bool`) или отрицательные значения — `(None, False)`;
    - `cache_read_tokens > prompt_tokens` — `(None, True)`; подгонка значения
      под `prompt_tokens` (clamp) запрещена;
    - иначе — `({"cached_tokens": cache_read_tokens}, False)`.

    `cache_creation_tokens` на wire не выдаётся (семантика creation не
    доказана, deferred): параметр принят для совместимости сигнатуры и на
    результат не влияет.
    """
    if cache_read_tokens is None or prompt_tokens is None:
        return None, False
    if not _is_count(cache_read_tokens) or not _is_count(prompt_tokens):
        return None, False
    if cache_read_tokens < 0 or prompt_tokens < 0:
        return None, False
    if cache_read_tokens > prompt_tokens:
        return None, True
    return {"cached_tokens": cache_read_tokens}, False


def _value(source: Any, key: str) -> Any:
    """Безопасное чтение поля из Mapping или SDK-объекта с атрибутами."""
    if isinstance(source, Mapping):
        return source.get(key)
    if source is None:
        return None
    try:
        return getattr(source, key, None)
    except (AttributeError, TypeError):
        return None


def _first_count(usage: Any, keys: tuple[str, ...]) -> int | None:
    if usage is None:
        return None
    for key in keys:
        val = _value(usage, key)
        if _is_count(val) and val >= 0:
            return val
    return None


def _collect_cache_read_counts(usage: Any) -> list[int]:
    """Собирает cache-read счётчики в порядке приоритета источников."""
    if usage is None:
        return []
    candidates = (
        _first_count(_value(usage, "prompt_tokens_details"), ("cached_tokens",)),
        _first_count(_value(usage, "input_tokens_details"), ("cached_tokens",)),
        *(_first_count(usage, (key,)) for key in CACHE_READ_KEYS),
    )
    return [cnt for cnt in candidates if cnt is not None]


def extract_cache_read_tokens_with_conflict(usage: Any) -> tuple[int | None, bool]:
    """Возвращает `(cache_read_tokens, alias_conflict)` по источникам cache-read."""
    counts = _collect_cache_read_counts(usage)
    if len(set(counts)) > 1:
        return None, True
    return (counts[0], False) if counts else (None, False)


def extract_cache_read_tokens(usage: Any) -> int | None:
    """Cache-read токены из usage апстрима; нет валидного значения — `None`."""
    counts = _collect_cache_read_counts(usage)
    return counts[0] if counts else None


def extract_cache_creation_tokens(usage: Any) -> int | None:
    """Cache-creation токены из usage апстрима; нет валидного значения — `None`."""
    return _first_count(usage, CACHE_CREATION_KEYS)


def _apply_cache(
    prompt: int, read_value: int | None, extras: tuple[object, ...],
    *, input_includes_cache: bool, normalized: bool,
) -> tuple[int, dict[str, int] | None, bool]:
    """Арифметика кэша: `(prompt, details, mismatch)` для `build_wire_usage`.

    `input_includes_cache=True` (апстрим уже включил кэш в `input_tokens`):
    реальная проверка апстрима — `cache_read <= input_tokens`; нарушение ->
    `mismatch=True`, детали на wire не выдаются (clamp запрещён).

    `input_includes_cache=False` (Anthropic/claude: `input_tokens` БЕЗ кэша):
    `prompt_tokens = input_tokens + cache_read + cache_creation`,
    `cached_tokens = cache_read`. Проверка `cached > prompt` здесь невозможна by
    construction (cache_read сам слагаемое prompt) и НЕ вычисляется.
    `normalized=True` — кэш уже учтён, extras не добавляются (AD-004).

    Политика нуля единая: `cached_tokens=0` выдаётся, когда апстрим явно сообщил
    нулевой cache-read; отсутствие данных (`None`) — `prompt_tokens_details`
    не выдаётся. `cache_creation` на wire не выдаётся (AD-004).
    """
    if input_includes_cache:
        details, mismatch = normalize_prompt_cache_details(prompt, read_value)
        return prompt, details, mismatch
    if not normalized:
        for extra in extras:
            if _is_count(extra):
                prompt += extra
    return prompt, ({"cached_tokens": read_value} if read_value is not None else None), False


def build_wire_usage(
    input_tokens: object,
    output_tokens: object,
    cache_read_tokens: object,
    cache_creation_tokens: int | None = None,
    *,
    input_includes_cache: bool,
    already_normalized: bool = False,
) -> tuple[dict, bool]:
    """Wire-`usage` OpenAI-контракта и флаг несогласованности кэша.

    Единственное место арифметики кэша для мостов. OpenAI-семантика: cached
    входит в `prompt_tokens`. Возвращает `(wire, inconsistent)`; ветки
    `input_includes_cache` и политика нуля описаны в `_apply_cache`.
    `inconsistent=True` и для заданного, но нечислового/отрицательного `cache_read`.

    Идемпотентность (AD-004): `prompt_tokens` в wire — маркер
    `NormalizedPromptTokens`; при `input_includes_cache=False` маркер или
    `already_normalized=True` означают, что кэш уже учтён и повторно не прибавляется.
    """
    prompt = input_tokens if _is_count(input_tokens) else 0
    completion = output_tokens if _is_count(output_tokens) else 0
    read_value: int | None = cache_read_tokens if _is_count(cache_read_tokens) else None
    inconsistent = cache_read_tokens is not None and read_value is None
    normalized = already_normalized or isinstance(input_tokens, NormalizedPromptTokens)
    prompt, details, mismatch = _apply_cache(
        prompt, read_value, (cache_read_tokens, cache_creation_tokens),
        input_includes_cache=input_includes_cache, normalized=normalized,
    )
    wire: dict = {
        "prompt_tokens": NormalizedPromptTokens(prompt),
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if details is not None:
        wire["prompt_tokens_details"] = details
    return wire, inconsistent or mismatch


def is_normalized_wire_usage(mapping: object) -> bool:
    """Wire-`usage` уже нормализован: маркер либо канонический `total == prompt + completion`."""
    if not isinstance(mapping, Mapping):
        return False
    usage = cast(Mapping[str, Any], mapping)
    prompt = usage.get("prompt_tokens")
    if isinstance(prompt, NormalizedPromptTokens):
        return True
    completion, total = usage.get("completion_tokens"), usage.get("total_tokens")
    return _is_count(prompt) and _is_count(completion) and _is_count(total) and total == prompt + completion


def build_wire_usage_idempotent(
    usage: Mapping[str, Any], *, input_includes_cache: bool
) -> tuple[dict, bool]:
    """`build_wire_usage` для mapping; нормализованный wire (в т.ч. после JSON) кэш не добавляет повторно."""
    norm = is_normalized_wire_usage(usage)
    in_keys = ("prompt_tokens",) if norm else ("input_tokens", "prompt_tokens")
    out_keys = ("completion_tokens",) if norm else ("output_tokens", "completion_tokens")
    return build_wire_usage(
        _first_count(usage, in_keys),
        _first_count(usage, out_keys),
        extract_cache_read_tokens(usage),
        extract_cache_creation_tokens(usage),
        input_includes_cache=input_includes_cache,
        already_normalized=norm,
    )


def positive_wire_usage(usage: object) -> dict | None:
    """Копия wire-`usage` с положительными счётчиками, иначе `None` (ошибка не обнуляет токены)."""
    if not isinstance(usage, Mapping):
        return None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")
    values: list[object] = [
        *(usage.get(k) for k in keys),  # pyright: ignore[reportUnknownMemberType]
        _wire_nested(usage, "prompt_tokens_details", "cached_tokens"),  # pyright: ignore[reportUnknownArgumentType]
        _wire_nested(usage, "completion_tokens_details", "reasoning_tokens"),  # pyright: ignore[reportUnknownArgumentType]
        _wire_nested(usage, "output_tokens_details", "reasoning_tokens"),  # pyright: ignore[reportUnknownArgumentType]
    ]
    positive = any(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in values)
    return dict(usage) if positive else None  # pyright: ignore[reportUnknownArgumentType]


def build_turn_wire_usage(
    usage: TurnUsage, *, include_cache_creation: bool = False
) -> dict[str, Any]:
    """Serialize canonical TurnUsage to OpenAI wire `usage` dict (single SSOT).

    `include_cache_creation=True` (feature flag, default `False`) дополнительно
    выдаёт `cache_creation_input_tokens`; при OFF форма wire неизменна (AD-004).
    """
    wire: dict[str, Any] = {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
    }
    if usage.cache_read_tokens is not None:
        wire["prompt_tokens_details"] = {"cached_tokens": usage.cache_read_tokens}
    if usage.reasoning_tokens is not None:
        wire["completion_tokens_details"] = {"reasoning_tokens": usage.reasoning_tokens}
    if (
        include_cache_creation
        and usage.cache_creation_tokens is not None
        and _is_count(usage.cache_creation_tokens)
    ):
        wire["cache_creation_input_tokens"] = usage.cache_creation_tokens
    return wire


def _wire_nested(mapping: Mapping[str, Any], parent: str, child: str) -> Any:
    sub = mapping.get(parent)
    return sub.get(child) if isinstance(sub, Mapping) else None


def turn_usage_from_wire(value: object, source: str) -> TurnUsage | None:
    """Parse an OpenAI wire `usage` mapping into canonical TurnUsage (fail-closed)."""
    if not isinstance(value, Mapping):
        return None
    mapping = cast(Mapping[str, Any], value)
    cached = _wire_nested(mapping, "prompt_tokens_details", "cached_tokens")
    if cached is None and "cached_tokens" in mapping:
        cached = mapping.get("cached_tokens")
    reasoning = _wire_nested(mapping, "completion_tokens_details", "reasoning_tokens")
    if reasoning is None and "reasoning_tokens" in mapping:
        reasoning = mapping.get("reasoning_tokens")
    update = UsageUpdate(
        input_tokens=mapping.get("prompt_tokens"),
        output_tokens=mapping.get("completion_tokens"),
        cache_read_tokens=cached,
        cache_creation_tokens=extract_cache_creation_tokens(mapping),
        reasoning_tokens=reasoning,
        reported_total_tokens=mapping.get("total_tokens"),
        input_includes_cache=True,
        output_includes_reasoning=True,
        source=source,
        scope=UsageScope.TURN_SNAPSHOT,
    )
    return normalize_usage_update(update).usage
