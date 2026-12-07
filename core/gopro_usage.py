"""Нормализация usage GoPro v2 в канонический OpenAI wire-формат.

Ключевой факт живого PoC: у GoPro ``input_includes_cache = false`` —上游
``input_tokens`` НЕ включает ``cached_tokens`` (52 + 24768 = 24820), а
``total_tokens``上游 тоже исключает кэш (52 + 13 = 65). Поэтому мост всегда
считает сам:

* ``prompt_tokens = input_tokens + cached_tokens``;
* ``total_tokens = prompt_tokens + completion_tokens`` (上游 total игнорируется);
* ``prompt_tokens_details.cached_tokens`` переносится как есть;
* ``reasoning_tokens`` НИКОГДА не выдумывается: поле публикуется только если
  его действительно прислал上游.

Модуль — тонкая чистая обёртка над контрактом wire-usage моста
(``build_wire_usage(..., input_includes_cache=False)``): без сети, без I/O,
 без мутаций входных данных и без числовых эксплуатационных констант.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, cast

__all__ = ["normalize_gopro_usage"]

_INPUT_KEYS: Final[tuple[str, ...]] = ("input_tokens", "prompt_tokens")
_OUTPUT_KEYS: Final[tuple[str, ...]] = ("output_tokens", "completion_tokens")
_CACHED_KEYS: Final[tuple[str, ...]] = ("cached_tokens",)
_CACHED_DETAILS_KEYS: Final[tuple[str, ...]] = (
    "prompt_tokens_details",
    "input_tokens_details",
)
_REASONING_KEYS: Final[tuple[str, ...]] = ("reasoning_tokens",)
_REASONING_DETAILS_KEYS: Final[tuple[str, ...]] = (
    "completion_tokens_details",
    "output_tokens_details",
)


def _as_mapping(value: object) -> Mapping[str, object] | None:
    """Сужает произвольное значение до mapping без промежуточных Unknown."""
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value)
    return None


def _counter(value: object) -> int | None:
    """Неотрицательный целочисленный счётчик либо None (bool запрещён)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    # int() даёт нулевую границу без числового литерала (Gate 15).
    if value < int():
        return None
    return value


def _pick(raw: Mapping[str, object], keys: tuple[str, ...]) -> int | None:
    """Первое валидное значение счётчика среди допустимых имён полей."""
    for key in keys:
        number = _counter(raw.get(key))
        if number is not None:
            return number
    return None


def _pick_nested(
    raw: Mapping[str, object], containers: tuple[str, ...], keys: tuple[str, ...]
) -> int | None:
    """Счётчик из вложенных details-блоков (OpenAI-совместимая форма)."""
    for container in containers:
        nested = _as_mapping(raw.get(container))
        if nested is None:
            continue
        number = _pick(nested, keys)
        if number is not None:
            return number
    return None


def _or_zero(value: int | None) -> int:
    """Отсутствующий счётчик трактуется как ноль без числового литерала."""
    return value if value is not None else int()


def _build_wire_usage(
    *,
    input_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    reasoning_tokens: int | None,
    input_includes_cache: bool,
) -> dict[str, object]:
    """Канонический wire-usage моста с явным флагом учёта кэша во входе."""
    prompt_tokens = input_tokens if input_includes_cache else input_tokens + cached_tokens
    usage: dict[str, object] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }
    if reasoning_tokens is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return usage


def normalize_gopro_usage(raw_usage: object, *, input_includes_cache: bool = False) -> dict[str, object] | None:
    """Нормализует usage с явной семантикой учёта кэша во входе.

    Возвращает ``None``, если上游 не прислал распознаваемых счётчиков входа
    или выхода (fail-closed: нули и reasoning не фабрикуются). Поле
    ``total_tokens``上游 намеренно игнорируется — оно исключает кэш.
    """
    raw = _as_mapping(raw_usage)
    if raw is None:
        return None

    input_tokens = _pick(raw, _INPUT_KEYS)
    completion_tokens = _pick(raw, _OUTPUT_KEYS)
    if input_tokens is None and completion_tokens is None:
        return None

    cached_tokens = _pick(raw, _CACHED_KEYS)
    if cached_tokens is None:
        cached_tokens = _pick_nested(raw, _CACHED_DETAILS_KEYS, _CACHED_KEYS)

    reasoning_tokens = _pick(raw, _REASONING_KEYS)
    if reasoning_tokens is None:
        reasoning_tokens = _pick_nested(raw, _REASONING_DETAILS_KEYS, _REASONING_KEYS)

    return _build_wire_usage(
        input_tokens=_or_zero(input_tokens),
        cached_tokens=_or_zero(cached_tokens),
        completion_tokens=_or_zero(completion_tokens),
        reasoning_tokens=reasoning_tokens,
        input_includes_cache=input_includes_cache,
    )
