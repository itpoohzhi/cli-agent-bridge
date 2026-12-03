"""Тонкий хук shadow/enforce валидации chat-запросов для POST-фасада (Wave 1)."""

from __future__ import annotations

import logging

from core.contract_shadow import (
    ContractViolationError,
    ValidationMode,
    current_validation_mode,
    observe_chat_request,
)
from core.error_taxonomy import BridgeErrorCode
from core.http_post_context import PostRequestContext
from core.zc_tools_http_guard import guard_zc_tools_post

_LOG = logging.getLogger(__name__)
_CHAT_COMPLETIONS_PATHS = frozenset({"/v1/chat/completions", "/chat/completions"})


def _normalized_path(context: PostRequestContext) -> str:
    raw = str(
        getattr(context, "path", "") or getattr(context.handler, "path", "") or ""
    )
    return raw.split("?", 1)[0].rstrip("/")


def observe_post_contract(context: PostRequestContext) -> bool:
    """Проверяет chat-запрос по Zero-Canon tools guard и SHADOW/ENFORCE."""
    if _normalized_path(context) not in _CHAT_COMPLETIONS_PATHS:
        return True
    if not guard_zc_tools_post(context):
        return False
    mode = current_validation_mode()
    if mode is ValidationMode.OFF:
        return True
    try:
        observe_chat_request(context.request)
    except ContractViolationError as exc:
        context.handler._reject(
            400,
            BridgeErrorCode.CONTRACT_VIOLATION.value,
            str(exc),
        )
        return False
    except Exception as exc:  # noqa: BLE001 - SHADOW режим всегда fail-open
        if mode is ValidationMode.SHADOW:
            _LOG.warning("contract_shadow_hook_error err=%s", type(exc).__name__)
            return True
        raise
    return True


__all__ = ["observe_post_contract"]
