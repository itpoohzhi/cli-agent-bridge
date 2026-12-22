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
]


def _normalize(raw: object) -> str | None:
    if isinstance(raw, str):
        value = raw.strip().lower()
        return value or None
    return None


def resolve_reasoning_summary(
    explicit: object = None, env: Mapping[str, str] | None = None
) -> str:
    """Явный override > env > default; недопустимое значение fail-closed.

    `none` — штатный kill-switch стриминга reasoning-сводок.
    """
    source = os.environ if env is None else env
    for raw in (explicit, source.get(REASONING_SUMMARY_ENV)):
        value = _normalize(raw)
        if value is None:
            continue
        if value not in VALID_REASONING_SUMMARIES:
            raise ValueError(
                f"invalid_reasoning_summary: {value!r} (expected one of {sorted(VALID_REASONING_SUMMARIES)})"
            )
        return value
    return DEFAULT_REASONING_SUMMARY


def enrich_reasoning_summary_params(
    params: dict[str, object],
    *,
    explicit: object = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Дополнить чистые turn/start параметры полем `summary` (аналог enrich_service_tier_params)."""
    params["summary"] = resolve_reasoning_summary(explicit, env)
    return params
