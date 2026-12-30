"""Чистая таблица решений допуска lossless-запросов без побочных эффектов."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from core.lossless_frame_plan import FramePlan

__all__ = (
    "AdmissionDecision",
    "AdmissionInput",
    "AdmissionVerdict",
    "decide_lossless_admission",
)


class AdmissionVerdict(str, Enum):
    """Итоговый вердикт политики допуска запроса."""

    ADMIT = "admit"
    REJECT_CAPACITY = "reject_capacity"
    REJECT_BUSY = "reject_busy"
    REJECT_PRECONDITION = "reject_precondition"
    REJECT_INVALID_CONFIG = "reject_invalid_config"


@dataclass(frozen=True, slots=True)
class AdmissionInput:
    """Входные данные для чистой оценки допуска запроса."""

    plan: FramePlan
    config_revision: str
    expected_revision: str | None = None
    multi_chunk_transfer_active: bool = False
    admission_slot_available: bool = True
    chunking_enabled: bool = True


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """Результат оценки допуска запроса с причиной и признаком повторимости."""

    verdict: AdmissionVerdict
    config_revision: str
    reason: str
    retryable: bool = False


def _reject(
    config_revision: str,
    verdict: AdmissionVerdict,
    reason: str,
    *,
    retryable: bool = False,
) -> AdmissionDecision:
    """Создаёт отказное решение допуска с явной причиной."""
    return AdmissionDecision(
        verdict=verdict,
        config_revision=config_revision,
        reason=reason,
        retryable=retryable,
    )


def _validate_config(inp: AdmissionInput) -> AdmissionDecision | None:
    """Проверяет корректность конфигурации и инвариантов плана кадров."""
    if not inp.config_revision.strip():
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_INVALID_CONFIG,
            "empty_config_revision",
        )
    if inp.plan.safe_frame_bytes <= 0:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_INVALID_CONFIG,
            "invalid_safe_frame_bytes",
        )
    if inp.plan.max_chunks <= 0:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_INVALID_CONFIG,
            "invalid_max_chunks",
        )
    if inp.plan.total_frames < 1:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_INVALID_CONFIG,
            "invalid_total_frames",
        )
    if inp.plan.raw_utf8_bytes < 0:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_INVALID_CONFIG,
            "invalid_raw_utf8_bytes",
        )
    return None


def _check_capacity(inp: AdmissionInput) -> AdmissionDecision | None:
    """Проверяет ограничения размера плана и доступность чанкинга."""
    if inp.plan.exceeds_limit:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_CAPACITY,
            "frame_count_exceeds_limit",
        )
    if not inp.chunking_enabled and inp.plan.is_multi_chunk:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_CAPACITY,
            "chunking_disabled_for_multi_chunk",
        )
    return None


def decide_lossless_admission(inp: AdmissionInput) -> AdmissionDecision:
    """Принимает решение о допуске запроса по плану кадров и состоянию шлюза."""
    invalid = _validate_config(inp)
    if invalid is not None:
        return invalid
    if not inp.admission_slot_available:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_BUSY,
            "admission_slot_unavailable",
            retryable=True,
        )
    if inp.expected_revision is not None and inp.expected_revision != inp.config_revision:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_PRECONDITION,
            "capacity_revision_mismatch",
        )
    capacity_rejection = _check_capacity(inp)
    if capacity_rejection is not None:
        return capacity_rejection
    # Короткие 1-frame запросы не блокируются активной multi-chunk передачей (анти-HoL).
    if inp.plan.is_multi_chunk and inp.multi_chunk_transfer_active:
        return _reject(
            inp.config_revision,
            AdmissionVerdict.REJECT_BUSY,
            "multi_chunk_transfer_active",
            retryable=True,
        )
    return AdmissionDecision(
        verdict=AdmissionVerdict.ADMIT,
        config_revision=inp.config_revision,
        reason="admitted",
        retryable=False,
    )
