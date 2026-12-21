"""Pure agent-agnostic context overflow errors with metadata-only loss receipts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final, cast

from core.lossless_contracts import LossReceipt, build_loss_receipt
from core.resident_identity import ResidentRequestError

OVERFLOW_HTTP_STATUS: Final[int] = 413
OVERFLOW_ERROR_TYPE: Final[str] = "invalid_request_error"
OVERFLOW_ERROR_CODE: Final[str] = "context_length_exceeded"
OVERFLOW_MESSAGE_PREFIX: Final[str] = "Prompt is too long: exceeds the context window"
_MAX_DETAIL_CHARS: Final[int] = 500
_CORE_ERROR_KEYS: Final[frozenset[str]] = frozenset(
    {"type", "code", "message", "x_bridge_loss", "detail"}
)


def build_context_overflow_from_receipt(
    receipt: LossReceipt,
    *,
    detail: str = "",
    redact_fn: Callable[[str], str] | None = None,
    extra_error_fields: Mapping[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    """Собирает каноническую ошибку с очищенной деталью и готовой квитанцией."""
    safe_detail = (redact_fn(detail) if redact_fn is not None else detail)[
        :_MAX_DETAIL_CHARS
    ]
    message = OVERFLOW_MESSAGE_PREFIX
    if safe_detail:
        message = f"{message}: {safe_detail}"
    error: dict[str, object] = {
        key: value
        for key, value in (extra_error_fields or {}).items()
        if key not in _CORE_ERROR_KEYS
    }
    error.update(
        type=OVERFLOW_ERROR_TYPE,
        code=OVERFLOW_ERROR_CODE,
        message=message,
        x_bridge_loss=receipt.to_wire_dict(),
    )
    if safe_detail:
        error["detail"] = safe_detail
    return receipt.http_status, {"error": error}


def build_context_overflow_wire(
    *,
    detail: str,
    prompt_raw: bytes,
    reason: str,
    digest_mode: str = "omitted",
    redact_fn: Callable[[str], str] | None = None,
    extra_error_fields: Mapping[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    """Формирует отказ 413 без усечения и без включения исходного промпта."""
    receipt = build_loss_receipt(
        reason=reason,
        http_status=OVERFLOW_HTTP_STATUS,
        prompt_raw=prompt_raw,
        delivered_bytes=0,
        chunk_count=1,
        chunk_index=0,
        digest_mode=digest_mode,
        truncated=False,
    )
    return build_context_overflow_from_receipt(
        receipt,
        detail=detail,
        redact_fn=redact_fn,
        extra_error_fields=extra_error_fields,
    )


def build_context_overflow_request_error(
    *,
    detail: str,
    prompt_raw: bytes,
    reason: str,
    digest_mode: str = "omitted",
) -> ResidentRequestError:
    """Единый эмиттер 413-отказа resident-контура (RATCHET-CTX-OVERFLOW-001).

    Единственная точка сборки `ResidentRequestError` переполнения контекста:
    статус/код/префикс берутся строго из констант фасада, деталь обрезается
    и никогда не содержит текст промпта.
    """
    http_status, wire = build_context_overflow_wire(
        detail=detail, prompt_raw=prompt_raw, reason=reason, digest_mode=digest_mode,
    )
    error = cast("Mapping[str, object]", wire["error"])
    return ResidentRequestError(
        http_status=http_status,
        code=str(error["code"]),
        message=str(error["message"]),
    )
