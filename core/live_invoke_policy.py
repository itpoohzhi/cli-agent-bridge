"""Env-политика live-нормализации текстовых invoke/execute-конвертов (LIVE-INVOKE-001).

Лист-модуль без I/O: читает только окружение через ``core.runtime_env``;
импортируется слоями, которым запрещён ``core.stdio_resident.config`` (BND-001).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from core.runtime_env import env_bool

FLAG_LIVE_INVOKE_NORMALIZATION_ENABLED = "BRIDGE_LIVE_INVOKE_NORMALIZATION_ENABLED"


def live_invoke_normalization_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Kill-switch `BRIDGE_LIVE_INVOKE_NORMALIZATION_ENABLED` (дефолт True).

    `0/false/no/off` возвращает fail-closed отказ `unexpected service tag: invoke`
    в strict-режимах (прежнее поведение инцидента 2026-12-22).
    """
    env = os.environ if environ is None else environ
    return env_bool(env, (FLAG_LIVE_INVOKE_NORMALIZATION_ENABLED,), True)
