"""Env-configurable reasoning summary policy for Codex app-server v2 turns.

Одиночный источник истины для параметра `summary` кадра `turn/start`
(app-server v2: `Option<ReasoningSummary>` = `auto|concise|detailed|none`).
Без параметра app-server не стримит reasoning-сводки: долгий ход на большом
контексте не даёт ни одного полезного чанка и рвётся по first_progress/idle
(инцидент req_1b4dea97c6091a1f: Vibe StreamStalledError 720s, мост 502 840s).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

REASONING_SUMMARY_ENV: Final[str] = "BRIDGE_CODEX_REASONING_SUMMARY"
VALID_REASONING_SUMMARIES: Final[frozenset[str]] = frozenset(
    {"auto", "concise", "detailed", "none"}
)
DEFAULT_REASONING_SUMMARY: Final[str] = "auto"

__all__ = [
    "DEFAULT_REASONING_SUMMARY",
    "REASONING_SUMMARY_ENV",
    "VALID_REASONING_SUMMARIES",
    "enrich_reasoning_summary_params",
    "resolve_reasoning_summary",
    "validate_reasoning_summary",
    "wire_summary_or_none",
]


def _normalize(raw: object, *, origin: str) -> str | None:
    """None — отсутствие; строка — нормализация; иной тип — ValueError (fail-closed)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(
            f"invalid_reasoning_summary: non-string {raw!r} at {origin} (expected str)"
        )
    value = raw.strip().lower()
    return value or None


def validate_reasoning_summary(raw: object, *, origin: str = "wire") -> str:
    """Строгий wire-валидатор: `auto|concise|detailed|none`; иное — ValueError.

    `None`/пустая строка — отсутствие настройки (возвращает default).
    """
    value = _normalize(raw, origin=origin)
    if value is None:
        return DEFAULT_REASONING_SUMMARY
    if value not in VALID_REASONING_SUMMARIES:
        raise ValueError(
            f"invalid_reasoning_summary: {value!r} at {origin} (expected one of {sorted(VALID_REASONING_SUMMARIES)})"
        )
    return value


def wire_summary_or_none(raw: object, *, origin: str = "wire") -> str | None:
    """Wire-граница: None/пустая строка — отсутствие (None); иное значение — строго.

    Нестроковое значение или недопустимая строка — ValueError (fail-closed до отправки кадра).
    """
    value = _normalize(raw, origin=origin)
    if value is None:
        return None
    if value not in VALID_REASONING_SUMMARIES:
        raise ValueError(
            f"invalid_reasoning_summary: {value!r} at {origin} (expected one of {sorted(VALID_REASONING_SUMMARIES)})"
        )
    return value


def resolve_reasoning_summary(
    explicit: object = None, env: Mapping[str, str] | None = None
) -> str:
    """Явный override > env > default; недопустимое значение fail-closed.

    `none` — штатный kill-switch стриминга reasoning-сводок.
    """
    source = os.environ if env is None else env
    value = _normalize(explicit, origin="explicit")
    if value is None:
        value = _normalize(source.get(REASONING_SUMMARY_ENV), origin="env")
    if value is None:
        return DEFAULT_REASONING_SUMMARY
    if value not in VALID_REASONING_SUMMARIES:
        raise ValueError(
            f"invalid_reasoning_summary: {value!r} (expected one of {sorted(VALID_REASONING_SUMMARIES)})"
        )
    return value


def enrich_reasoning_summary_params(
    params: dict[str, object],
    *,
    explicit: object = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Дополнить чистые turn/start параметры полем `summary` (аналог enrich_service_tier_params)."""
    params["summary"] = resolve_reasoning_summary(explicit, env)
    return params
