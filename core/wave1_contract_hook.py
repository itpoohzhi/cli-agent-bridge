"""Тонкий хук shadow/enforce валидации chat-запросов для POST-фасада (Wave 1)."""

from __future__ import annotations

from core.contract_shadow import ContractViolationError, observe_chat_request
from core.error_taxonomy import BridgeErrorCode
from core.http_post_context import PostRequestContext


def observe_post_contract(context: PostRequestContext) -> bool:
    """Проверяет chat-запрос по SHADOW/ENFORCE; при ENFORCE-нарушении отдаёт HTTP 400."""
    try:
        observe_chat_request(context.request)
    except ContractViolationError as exc:
        context.handler._reject(
            400,
            BridgeErrorCode.CONTRACT_VIOLATION.value,
            str(exc),
        )
        return False
    return True


__all__ = ["observe_post_contract"]
