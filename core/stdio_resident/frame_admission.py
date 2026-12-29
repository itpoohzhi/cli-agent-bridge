"""Контроль размера резидентного кадра до первой операции записи."""

from __future__ import annotations

from dataclasses import dataclass

from core.agy_extended_frame_policy import bounded_frame_ceiling
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES

__all__ = [
    "FrameAdmissionResult",
    "admit_resident_frame",
]


@dataclass(frozen=True, slots=True)
class FrameAdmissionResult:
    """Неизменяемое решение о допуске кадра и однократной передаче."""

    accepted: bool
    frame_bytes: bytes
    encoded_bytes: int
    threshold_bytes: int
    handoff_count: int
    fallback_category: str | None
    chunking_enabled: bool = False

    def __post_init__(self) -> None:
        # OPEN-03: запрещаем разбиение даже при прямом создании результата.
        if self.chunking_enabled:
            raise ValueError("Разбиение резидентных кадров запрещено")


def admit_resident_frame(
    frame_bytes: bytes,
    *,
    threshold_bytes: int = HARD_FRAME_CLAMP_BYTES,
    max_ceiling: int = HARD_FRAME_CLAMP_BYTES,
    enabled: bool = False,
    already_handed_off: bool = False,
) -> FrameAdmissionResult:
    """Проверяет размер закодированного кадра без операций ввода-вывода.

    Ограничение размера обязательно независимо от состояния флага.
    Потолок max_ceiling не может превысить измеренный расширенный предел.
    При отказе исходный кадр не попадает в доступный для записи буфер.
    """
    # Флаг сохраняется для совместимости и не отменяет жёсткий предел.
    _ = enabled
    effective_threshold = min(max(1, threshold_bytes), bounded_frame_ceiling(max_ceiling))
    size = len(frame_bytes)

    if size <= effective_threshold:
        return FrameAdmissionResult(
            accepted=True,
            frame_bytes=frame_bytes,
            encoded_bytes=size,
            threshold_bytes=effective_threshold,
            handoff_count=0,
            fallback_category=None,
            chunking_enabled=False,
        )

    # Повторный отказ не должен запускать новый цикл передачи.
    return FrameAdmissionResult(
        accepted=False,
        frame_bytes=b"",
        encoded_bytes=size,
        threshold_bytes=effective_threshold,
        handoff_count=0 if already_handed_off else 1,
        fallback_category="frame_oversize",
        chunking_enabled=False,
    )
