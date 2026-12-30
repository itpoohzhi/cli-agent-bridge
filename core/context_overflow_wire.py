"""Агент-агностические ошибки переполнения контекста с metadata-only квитанциями."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Final, cast

from core.lossless_contracts import LossReceipt, build_loss_receipt
from core.resident_capacity_envelope import CapacityEnvelope
from core.resident_identity import ResidentRequestError

OVERFLOW_HTTP_STATUS: Final[int] = 413
OVERFLOW_ERROR_TYPE: Final[str] = "invalid_request_error"
OVERFLOW_ERROR_CODE: Final[str] = "context_length_exceeded"
OVERFLOW_MESSAGE_PREFIX: Final[str] = "Prompt is too long: exceeds the context window"
CONTEXT_OVERFLOW_MARKERS: Final[tuple[str, ...]] = (
    "context_length_exceeded",
    "context_window_exceeded",
    "prompt is too long",
    "prompt_too_large",
    "prompt too large",
    "exceeds the context window",
    "maximum context length",
    "input exceeds the maximum length",
)
_MAX_INPUT_LENGTH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:input|prompt|request|context|messages?)\b[^.\n]{0,40}\bexceeds the maximum length\b",
    re.IGNORECASE,
)
_MAX_DETAIL_CHARS: Final[int] = 500
_CORE_ERROR_KEYS: Final[frozenset[str]] = frozenset(
    {"type", "code", "message", "x_bridge_loss", "detail", "capacity"}
)


class ResidentCapacityRequestError(ResidentRequestError):
    """Отказ 413 resident-контура с прикреплённым wire-телом `error.capacity/v1`."""

    wire_body: Mapping[str, object]

    def __init__(
        self,
        *,
        http_status: int,
        code: str,
        message: str,
        wire_body: Mapping[str, object],
    ) -> None:
        super().__init__(http_status=http_status, code=code, message=message)
        object.__setattr__(self, "wire_body", wire_body)


def is_context_overflow_text(text: str) -> bool:
    """Возвращает True, если текст ошибки сигнализирует о переполнении контекста."""
    lower = text.lower()
    if any(marker in lower for marker in CONTEXT_OVERFLOW_MARKERS):
        return True
    return _MAX_INPUT_LENGTH_RE.search(lower) is not None


def build_context_overflow_from_receipt(
    receipt: LossReceipt,
    *,
    detail: str = "",
    redact_fn: Callable[[str], str] | None = None,
    extra_error_fields: Mapping[str, object] | None = None,
    capacity: CapacityEnvelope | None = None,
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
    if capacity is not None:
        error["capacity"] = capacity.to_wire_dict()
    return receipt.http_status, {"error": error}


def build_context_overflow_wire(
    *,
    detail: str,
    prompt_raw: bytes,
    reason: str,
    digest_mode: str = "omitted",
    redact_fn: Callable[[str], str] | None = None,
    extra_error_fields: Mapping[str, object] | None = None,
    capacity: CapacityEnvelope | None = None,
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
        capacity=capacity,
    )


def build_context_overflow_request_error(
    *,
    detail: str,
    prompt_raw: bytes,
    reason: str,
    digest_mode: str = "omitted",
    capacity: CapacityEnvelope | None = None,
) -> ResidentRequestError:
    """Единый эмиттер 413-отказа resident-контура (RATCHET-CTX-OVERFLOW-001).

    Единственная точка сборки `ResidentRequestError` переполнения контекста:
    статус/код/префикс берутся строго из констант фасада, деталь обрезается
    и никогда не содержит текст промпта.
    """
    http_status, wire = build_context_overflow_wire(
        detail=detail,
        prompt_raw=prompt_raw,
        reason=reason,
        digest_mode=digest_mode,
        capacity=capacity,
    )
    error = cast("Mapping[str, object]", wire["error"])
    if capacity is not None:
        return ResidentCapacityRequestError(
            http_status=http_status,
            code=str(error["code"]),
            message=str(error["message"]),
            wire_body=wire,
        )
    return ResidentRequestError(
        http_status=http_status,
        code=str(error["code"]),
        message=str(error["message"]),
    )


def build_wire_capacity_request_error(
    *,
    capacity: CapacityEnvelope,
    detail: str,
    prompt_raw: bytes,
    reason: str,
    digest_mode: str = "omitted",
) -> ResidentCapacityRequestError:
    """Собирает 413-отказ с wire-ёмкостью `error.capacity/v1` и `x_bridge_loss`."""
    http_status, wire = build_context_overflow_wire(
        detail=detail,
        prompt_raw=prompt_raw,
        reason=reason,
        digest_mode=digest_mode,
        capacity=capacity,
    )
    error = cast("Mapping[str, object]", wire["error"])
    return ResidentCapacityRequestError(
        http_status=http_status,
        code=str(error["code"]),
        message=str(error["message"]),
        wire_body=wire,
    )
