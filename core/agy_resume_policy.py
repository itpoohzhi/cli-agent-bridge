"""Политика resume разговоров AGY: чистый фасад над флагом конфигурации."""

from __future__ import annotations

from core.agy_flag_config import read_agy_flag_bool

AGY_RESUME_FLAG = "BRIDGE_AGY_CONVERSATION_RESUME_ENABLED"


def agy_resume_enabled() -> bool:
    """Читает флаг resume через единый резолвер AGY без кэша (default False)."""
    return read_agy_flag_bool(AGY_RESUME_FLAG, default=False)
