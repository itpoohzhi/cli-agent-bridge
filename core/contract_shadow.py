"""Observe-only stdlib shadow DTO validator gated by DynamicFlagSource."""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from core.contracts_v1 import (
    FinishReason,
    ReceiptEnvelope,
    ReceiptStatus,
    ToolCall,
    TurnEnvelope,
    TurnResultV1,
)
from core.runtime_env import DynamicFlagSource

_LOG = logging.getLogger(__name__)
FLAG_CONTRACT_SHADOW: Final[str] = "BRIDGE_CONTRACT_SHADOW"
FLAG_CONTRACT_ENFORCE: Final[str] = "BRIDGE_CONTRACT_ENFORCE"
_SHADOW_SRC: Final[DynamicFlagSource] = DynamicFlagSource(
    FLAG_CONTRACT_SHADOW, default=False
)
_ENFORCE_SRC: Final[DynamicFlagSource] = DynamicFlagSource(
    FLAG_CONTRACT_ENFORCE, default=False
)


class ValidationMode(StrEnum):
    """Режим работы валидатора контрактов."""

    OFF = "off"
    SHADOW = "shadow"
    ENFORCE = "enforce"


@dataclass(frozen=True, slots=True)
class ContractViolation:
    """Одно структурированное нарушение контракта."""

    field: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ShadowValidationReport:
    """Итог проверки контракта; при mode=OFF переиспользуется статический синглтон."""

    ok: bool
    violations: tuple[ContractViolation, ...]
    mode: ValidationMode
    target: str = ""


_OFF_REPORT: Final[ShadowValidationReport] = ShadowValidationReport(
    ok=True, violations=(), mode=ValidationMode.OFF
)


class ContractViolationError(ValueError):
    """Исключение режима `enforce=True`; в `shadow` никогда не выбрасывается."""

    def __init__(self, report: ShadowValidationReport) -> None:
        self.report = report
        codes = ", ".join(v.code for v in report.violations)
        super().__init__(f"contract_violation ({report.target}): {codes}")


class _ShadowMetrics:
    """Потокобезопасные observe-only счётчики проверок и нарушений."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._checked = self._passed = self._failed = self._enforced_blocked = 0
        self._by_code: dict[str, int] = {}

    def record(self, report: ShadowValidationReport, *, blocked: bool) -> None:
        with self._lock:
            self._checked += 1
            if report.ok:
                self._passed += 1
                return
            self._failed += 1
            if blocked:
                self._enforced_blocked += 1
            for item in report.violations:
                self._by_code[item.code] = self._by_code.get(item.code, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "checked": self._checked,
                "passed": self._passed,
                "failed": self._failed,
                "enforced_blocked": self._enforced_blocked,
                "by_code": dict(self._by_code),
            }

    def reset(self) -> None:
        with self._lock:
            self._checked = self._passed = self._failed = self._enforced_blocked = 0
            self._by_code.clear()


_METRICS = _ShadowMetrics()


def current_validation_mode() -> ValidationMode:
    """Читает `BRIDGE_CONTRACT_ENFORCE` / `BRIDGE_CONTRACT_SHADOW` (оба default=False)."""
    if _ENFORCE_SRC.enabled():
        return ValidationMode.ENFORCE
    return ValidationMode.SHADOW if _SHADOW_SRC.enabled() else ValidationMode.OFF


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_seq(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )


def _v(field: str, code: str, msg: str) -> ContractViolation:
    return ContractViolation(field, code, msg)


def _check_messages(raw: object, out: list[ContractViolation]) -> None:
    if not _is_seq(raw) or not raw:
        out.append(_v("messages", "messages_invalid", "non-empty list required"))
        return
    assert isinstance(raw, Sequence)
    for idx, msg in enumerate(raw):
        if not isinstance(msg, Mapping):
            out.append(_v(f"messages[{idx}]", "message_not_object", "must be mapping"))
        elif not _nonempty(msg.get("role")):
            out.append(
                _v(f"messages[{idx}].role", "message_role_invalid", "str required")
            )


def _check_scalars(payload: Mapping[str, Any], out: list[ContractViolation]) -> None:
    stream = payload.get("stream")
    if stream is not None and type(stream) is not bool:
        out.append(_v("stream", "stream_not_bool", "bool required"))
    max_tok = payload.get("max_tokens")
    if max_tok is not None and (type(max_tok) is not int or max_tok <= 0):
        out.append(_v("max_tokens", "max_tokens_invalid", "positive int required"))
    temp = payload.get("temperature")
    if temp is not None and (
        type(temp) not in (int, float) or not math.isfinite(float(temp))
    ):
        out.append(_v("temperature", "temperature_invalid", "finite number required"))


def validate_chat_request_mapping(
    payload: Mapping[str, Any],
) -> tuple[ContractViolation, ...]:
    """Lenient P-2 проверка: неизвестные клиентские расширения не отклоняются."""
    out: list[ContractViolation] = []
    if not isinstance(payload, Mapping):
        return (_v("body", "body_not_object", "mapping required"),)
    if not _nonempty(payload.get("model")):
        out.append(_v("model", "model_invalid", "non-empty str required"))
    _check_messages(payload.get("messages"), out)
    _check_scalars(payload, out)
    tools = payload.get("tools")
    if tools is not None and (
        not _is_seq(tools) or any(not isinstance(t, Mapping) for t in tools)
    ):
        out.append(_v("tools", "tools_invalid", "list of mappings required"))
    return tuple(out)


def validate_turn_envelope(envelope: TurnEnvelope) -> tuple[ContractViolation, ...]:
    """Проверяет обязательные идентификаторы и sliding-window политику K2."""
    out = [
        _v(attr, f"{attr}_empty", f"{attr} is required")
        for attr in ("turn_id", "request_id", "model", "canon_version")
        if not _nonempty(getattr(envelope, attr, ""))
    ]
    out.extend(
        _v("sliding_window", err, f"invalid sliding_window: {err}")
        for err in envelope.sliding_window.validate()
    )
    return tuple(out)


def validate_turn_result(result: TurnResultV1) -> tuple[ContractViolation, ...]:
    """Проверяет типизированный итог хода V1."""
    out: list[ContractViolation] = []
    if not _nonempty(result.turn_id):
        out.append(_v("turn_id", "turn_id_empty", "turn_id is required"))
    if not isinstance(result.finish_reason, FinishReason):
        out.append(
            _v("finish_reason", "finish_reason_invalid", "FinishReason required")
        )
    if result.usage.input_tokens < 0 or result.usage.output_tokens < 0:
        out.append(_v("usage", "usage_negative", "non-negative tokens required"))
    if any(not isinstance(call, ToolCall) for call in result.tool_calls):
        out.append(_v("tool_calls", "tool_call_type_invalid", "ToolCall required"))
    return tuple(out)


def validate_receipt(receipt: ReceiptEnvelope) -> tuple[ContractViolation, ...]:
    """Проверяет инварианты квитанции доставки K7."""
    out = [
        _v(attr, f"{attr}_empty", f"{attr} is required")
        for attr in ("receipt_id", "request_id", "canon_version")
        if not _nonempty(getattr(receipt, attr, ""))
    ]
    if not isinstance(receipt.status, ReceiptStatus):
        out.append(_v("status", "receipt_status_invalid", "ReceiptStatus required"))
    if min(receipt.input_bytes, receipt.delivered_bytes, receipt.dropped_bytes) < 0:
        out.append(_v("bytes", "receipt_bytes_negative", "non-negative bytes required"))
    if not (100 <= receipt.http_status <= 599):
        out.append(
            _v("http_status", "http_status_invalid", "valid HTTP status required")
        )
    return tuple(out)


def _finalize(
    target: str, violations: tuple[ContractViolation, ...], mode: ValidationMode
) -> ShadowValidationReport:
    report = ShadowValidationReport(not violations, violations, mode, target)
    blocked = not report.ok and mode is ValidationMode.ENFORCE
    _METRICS.record(report, blocked=blocked)
    if not report.ok:
        codes = ",".join(v.code for v in violations)
        _LOG.warning("contract_%s target=%s codes=%s", mode.value, target, codes)
    if blocked:
        raise ContractViolationError(report)
    return report


def observe_chat_request(
    payload: Mapping[str, Any], *, mode: ValidationMode | None = None
) -> ShadowValidationReport:
    """Проверяет ingress-словарь; при OFF возвращает синглтон без аллокаций."""
    eff = current_validation_mode() if mode is None else mode
    if eff is ValidationMode.OFF:
        return _OFF_REPORT
    return _finalize("chat_request", validate_chat_request_mapping(payload), eff)


def observe_turn_envelope(
    envelope: TurnEnvelope, *, mode: ValidationMode | None = None
) -> ShadowValidationReport:
    """Проверяет TurnEnvelope K2 в shadow/enforce режиме."""
    eff = current_validation_mode() if mode is None else mode
    if eff is ValidationMode.OFF:
        return _OFF_REPORT
    return _finalize("turn_envelope", validate_turn_envelope(envelope), eff)


def observe_turn_result(
    result: TurnResultV1, *, mode: ValidationMode | None = None
) -> ShadowValidationReport:
    """Проверяет TurnResultV1 в shadow/enforce режиме."""
    eff = current_validation_mode() if mode is None else mode
    if eff is ValidationMode.OFF:
        return _OFF_REPORT
    return _finalize("turn_result", validate_turn_result(result), eff)


def observe_receipt(
    receipt: ReceiptEnvelope, *, mode: ValidationMode | None = None
) -> ShadowValidationReport:
    """Проверяет ReceiptEnvelope K7 в shadow/enforce режиме."""
    eff = current_validation_mode() if mode is None else mode
    if eff is ValidationMode.OFF:
        return _OFF_REPORT
    return _finalize("receipt", validate_receipt(receipt), eff)


def shadow_metrics_snapshot() -> dict[str, Any]:
    """Снимок observe-only счётчиков валидатора контрактов."""
    return _METRICS.snapshot()


def reset_shadow_metrics() -> None:
    """Сброс счётчиков валидатора контрактов (для изолированных тестов)."""
    _METRICS.reset()
