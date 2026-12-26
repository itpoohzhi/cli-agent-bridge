"""Политика resume разговоров AGY: чистый фасад над флагом конфигурации."""

from __future__ import annotations

from core.agy_flag_config import read_agy_flag_bool

AGY_RESUME_FLAG = "BRIDGE_AGY_CONVERSATION_RESUME_ENABLED"
AGY_RESUME_V2_FLAG = "BRIDGE_AGY_RESUME_V2_ENABLED"
AGY_OP_LEDGER_V2_FLAG = "BRIDGE_AGY_OP_LEDGER_V2_ENABLED"


def agy_resume_enabled() -> bool:
    """Читает флаг resume через единый резолвер AGY без кэша (default False)."""
    return read_agy_flag_bool(AGY_RESUME_FLAG, default=False)


def agy_resume_v2_enabled() -> bool:
    """Читает флаг resume v2 через единый резолвер AGY."""
    return read_agy_flag_bool(AGY_RESUME_V2_FLAG, default=False)


def agy_op_ledger_v2_enabled() -> bool:
    """Читает флаг журнала операций v2 через единый резолвер AGY."""
    return read_agy_flag_bool(AGY_OP_LEDGER_V2_FLAG, default=False)
