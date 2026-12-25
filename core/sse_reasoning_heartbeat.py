"""Reasoning-heartbeat для клиентских SSE-стримов, молчащих на долгих размышлениях.

Причина: клиенты считают молчание обрывом. Mistral Vibe (`stream_guard.py` из
`Vibe.app`) игнорирует SSE-комментарии `: keepalive` и сбрасывает таймер только
на реальные дельты; окна — 720 с до первого вывода и 300 с тишины после него.
Codex app-server (0.177.4) reasoning-дельт не шлёт вовсе — сводка приходит лишь
в `item/completed`, поэтому долгий ход без content-дельт обрывается клиентом.

Модуль отдаёт настройки kill-switch-гейта (`dynamic_config.json > env > default`,
дефолт — выключено) и текст маркера. Интервал по умолчанию 120 с — строго меньше
`STREAM_IDLE_SECONDS = 300` из Vibe.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

HEARTBEAT_ENABLED_FLAG: Final[str] = "BRIDGE_SSE_REASONING_HEARTBEAT_ENABLED"
HEARTBEAT_INTERVAL_ENV: Final[str] = "BRIDGE_SSE_REASONING_HEARTBEAT_INTERVAL_S"
HEARTBEAT_TEXT_ENV: Final[str] = "BRIDGE_SSE_REASONING_HEARTBEAT_TEXT"
# Окна Vibe: 300 с тишины после старта вывода, 720 с до первого вывода.
# F-010/F-015 (Совет r1): верх клампа строго меньше idle-окна клиента с запасом
# на шаг цикла keepalive (15 с) и задержки доставки.
DEFAULT_INTERVAL_S: Final[float] = 120.0
MIN_INTERVAL_S: Final[float] = 15.0
MAX_INTERVAL_S: Final[float] = 240.0
DEFAULT_TEXT: Final[str] = "…"

__all__ = [
    "DEFAULT_INTERVAL_S",
    "DEFAULT_TEXT",
    "HEARTBEAT_ENABLED_FLAG",
    "HEARTBEAT_INTERVAL_ENV",
    "HEARTBEAT_TEXT_ENV",
    "MAX_INTERVAL_S",
    "MIN_INTERVAL_S",
    "heartbeat_enabled",
    "heartbeat_interval_s",
    "heartbeat_text",
]


def heartbeat_enabled(
    environ: Mapping[str, str] | None = None, *, config_path: Path | None = None
) -> bool:
    """Fail-closed kill-switch: `dynamic_config.json > env > default(false)`."""
    path = resolve_hub_dynamic_config(environ) if config_path is None else config_path
    try:
        return read_gigarc_bool(
            HEARTBEAT_ENABLED_FLAG, path, environ=environ, default=False
        )
    except Exception:
        return False


def heartbeat_interval_s(
    environ: Mapping[str, str] | None = None, *, config_path: Path | None = None
) -> float:
    """Интервал между heartbeat-дельтами, зажатый в [15, 240] с (< idle-окна клиента)."""
    env = os.environ if environ is None else environ
    raw: object = _config_value(HEARTBEAT_INTERVAL_ENV, env, config_path)
    if raw is None:
        raw = env.get(HEARTBEAT_INTERVAL_ENV)
    try:
        value = (
            float(str(raw).strip())
            if raw is not None and not isinstance(raw, bool)
            else DEFAULT_INTERVAL_S
        )
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_INTERVAL_S
    return min(MAX_INTERVAL_S, max(MIN_INTERVAL_S, value))


def heartbeat_text(
    environ: Mapping[str, str] | None = None, *, config_path: Path | None = None
) -> str:
    """Текст маркера в `delta.reasoning_content`; непустой и однострочный."""
    env = os.environ if environ is None else environ
    raw: object = _config_value(HEARTBEAT_TEXT_ENV, env, config_path)
    if raw is None:
        raw = env.get(HEARTBEAT_TEXT_ENV)
    if not isinstance(raw, str):
        return DEFAULT_TEXT
    text = " ".join(raw.split())
    return text or DEFAULT_TEXT


def _config_value(key: str, env: Mapping[str, str], config_path: Path | None) -> object:
    path = resolve_hub_dynamic_config(env) if config_path is None else config_path
    try:
        from core.runtime_env import read_config_snapshot

        snapshot = read_config_snapshot(str(path))
    except Exception:
        return None
    if not isinstance(snapshot, Mapping):
        # read_config_snapshot возвращает None, когда dynamic_config.json отсутствует
        # (чистое окружение CI/песочницы) — fail-closed к env/дефолту.
        return None
    value = snapshot.get(key)
    return (
        value
        if value is not None
        else snapshot.get("BRIDGE_STREAM_" + key.removeprefix("BRIDGE_"))
    )
