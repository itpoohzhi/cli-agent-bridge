"""Классификация ошибок и политик отказа хода по структурным признакам."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import os
from types import MappingProxyType
from typing import Final

from core.agy_v2_wire import map_v2_turn_error_outcome as classify_v2_outcome_error

__all__ = (
    "FLAG_EARLY_STOP_ISOLATION",
    "NEUTRAL_FORMAT_ERROR_KINDS",
    "PASSTHROUGH_FORMAT_ERROR_CODES",
    "TurnErrorClass",
    "TurnFailureDecision",
    "classify_neutral_format_error",
    "classify_passthrough_format_error",
    "classify_turn_failure",
    "classify_v2_outcome_error",
    "format_discard_reason",
    "is_early_stop_isolation_enabled",
)

FLAG_EARLY_STOP_ISOLATION: Final[str] = "BRIDGE_EARLY_STOP_ISOLATION_ENABLED"
_EARLY_STOP_REASON: Final[str] = "native_tool_early_stop"
_TRUTHY_FLAG_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_OK_STATES: Final[frozenset[str]] = frozenset({"ok", "completed"})
_QUOTA_ERROR_KINDS: Final[frozenset[str]] = frozenset({"quota_exceeded", "rate_limit"})

NEUTRAL_FORMAT_ERROR_KINDS: Final[frozenset[str]] = frozenset({
    "malformed_tool_call",
    "unclosed_tool_call",
    "unauthorized_tool_call",
})
PASSTHROUGH_FORMAT_ERROR_CODES: Final[Mapping[str, str]] = MappingProxyType({
    "tool_call_parse_error": "malformed_tool_call",
    "upstream_tool_mode_violation": "unauthorized_tool_call",
})


class TurnErrorClass(str, Enum):
    """Классы исходов хода для разделения поведения модели и инфры."""

    OK = "ok"
    FORMAT_DISCARD = "format_discard"
    MODEL_BEHAVIOR_EARLY_STOP = "model_behavior_early_stop"
    CLIENT_CAPACITY = "client_capacity"
    INFRA_QUOTA = "infra_quota"
    INFRA_PROCESS = "infra_process"


@dataclass(frozen=True, slots=True)
class TurnFailureDecision:
    """Неизменяемое решение политики штрафа и учёта отказа хода."""

    error_class: TurnErrorClass
    penalize_model: bool
    record_failure: bool
    reason: str


_POLICY_BY_CLASS: Final[Mapping[TurnErrorClass, tuple[bool, bool]]] = MappingProxyType({
    TurnErrorClass.OK: (False, False),
    TurnErrorClass.FORMAT_DISCARD: (False, False),
    TurnErrorClass.MODEL_BEHAVIOR_EARLY_STOP: (False, False),
    TurnErrorClass.CLIENT_CAPACITY: (False, False),
    TurnErrorClass.INFRA_QUOTA: (True, True),
    TurnErrorClass.INFRA_PROCESS: (True, True),
})

_KIND_TO_CLASS: Final[Mapping[str, TurnErrorClass]] = MappingProxyType({
    **{kind: TurnErrorClass.FORMAT_DISCARD for kind in NEUTRAL_FORMAT_ERROR_KINDS},
    "context_length_exceeded": TurnErrorClass.CLIENT_CAPACITY,
    "quota_exceeded": TurnErrorClass.INFRA_QUOTA,
    "rate_limit": TurnErrorClass.INFRA_QUOTA,
})


def classify_neutral_format_error(error_kind: str | None) -> str | None:
    if isinstance(error_kind, str) and error_kind in NEUTRAL_FORMAT_ERROR_KINDS:
        return error_kind
    return None


def classify_passthrough_format_error(error_code: str | None) -> str | None:
    return PASSTHROUGH_FORMAT_ERROR_CODES.get(error_code) if isinstance(error_code, str) else None


def format_discard_reason(error_kind: str | None, error_code: str | None = None) -> str | None:
    return classify_neutral_format_error(error_kind) or classify_passthrough_format_error(error_code)


def is_early_stop_isolation_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Проверить kill-switch изоляции native_tool_early_stop (по умолчанию False)."""
    source = os.environ if env is None else env
    raw = source.get(FLAG_EARLY_STOP_ISOLATION)
    return isinstance(raw, str) and raw.strip().lower() in _TRUTHY_FLAG_VALUES


def _normalize_token(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_early_stop(norm_kind: str, norm_text: str) -> bool:
    return norm_kind == _EARLY_STOP_REASON or (not norm_kind and norm_text == _EARLY_STOP_REASON)


def _decision(error_class: TurnErrorClass, reason: str) -> TurnFailureDecision:
    penalize_model, record_failure = _POLICY_BY_CLASS[error_class]
    return TurnFailureDecision(
        error_class=error_class,
        penalize_model=penalize_model,
        record_failure=record_failure,
        reason=reason,
    )


def _valid_http_status(http_status: int | None) -> int | None:
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        return http_status
    return None


def _is_ok_turn(
    norm_state: str, norm_kind: str, norm_text: str, status: int | None
) -> bool:
    if norm_state.lower() not in _OK_STATES or norm_kind or norm_text:
        return False
    return status is None or (200 <= status < 300)


def _fallback_reason(norm_kind: str, norm_text: str, status: int | None) -> str:
    if norm_kind:
        return norm_kind
    if norm_text == _EARLY_STOP_REASON:
        return _EARLY_STOP_REASON
    if status is not None:
        return f"http_{status}"
    return "infra_process"


def classify_turn_failure(
    error_kind: str | None,
    *,
    state: str | None = None,
    http_status: int | None = None,
    error_text: str | None = None,
    isolate_early_stop: bool = False,
) -> TurnFailureDecision:
    """Классифицировать исход хода в детерминированное решение политики отказов."""
    norm_kind = _normalize_token(error_kind)
    norm_text = _normalize_token(error_text)
    norm_state = _normalize_token(state)
    status = _valid_http_status(http_status)
    if not isolate_early_stop:
        if norm_kind in NEUTRAL_FORMAT_ERROR_KINDS:
            return _decision(TurnErrorClass.FORMAT_DISCARD, norm_kind)
        if _is_ok_turn(norm_state, norm_kind, norm_text, status):
            return _decision(TurnErrorClass.OK, "ok")
        return _decision(
            TurnErrorClass.INFRA_PROCESS, _fallback_reason(norm_kind, norm_text, status)
        )
    if norm_kind in _QUOTA_ERROR_KINDS:
        return _decision(TurnErrorClass.INFRA_QUOTA, norm_kind)
    if status == 429:
        return _decision(TurnErrorClass.INFRA_QUOTA, "http_429")
    if (by_kind := _KIND_TO_CLASS.get(norm_kind)) is not None:
        return _decision(by_kind, norm_kind)
    if status == 413:
        return _decision(TurnErrorClass.CLIENT_CAPACITY, "http_413")
    if _is_early_stop(norm_kind, norm_text):
        return _decision(TurnErrorClass.MODEL_BEHAVIOR_EARLY_STOP, _EARLY_STOP_REASON)
    if _is_ok_turn(norm_state, norm_kind, norm_text, status):
        return _decision(TurnErrorClass.OK, "ok")
    return _decision(
        TurnErrorClass.INFRA_PROCESS, _fallback_reason(norm_kind, norm_text, status)
    )
