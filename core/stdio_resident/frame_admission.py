"""Контроль размера резидентного кадра до первой операции записи."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.tool_schema_balanced import (
    compact_tool_schemas,
    verify_structural_equivalence,
)

__all__ = [
    "FrameAdmissionResult",
    "admit_resident_frame",
    "admit_or_compact_tools",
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
    enabled: bool = False,
    already_handed_off: bool = False,
) -> FrameAdmissionResult:
    """Проверяет размер закодированного кадра без операций ввода-вывода.

    Ограничение размера обязательно независимо от состояния флага.
    При отказе исходный кадр не попадает в доступный для записи буфер.
    """
    # Флаг сохраняется для совместимости и не отменяет жёсткий предел.
    _ = enabled
    effective_threshold = min(max(1, threshold_bytes), HARD_FRAME_CLAMP_BYTES)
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


def admit_or_compact_tools(
    tools: Sequence[object],
    *,
    compact_mode: str = "off",
    encode_fn: Callable[[Sequence[object]], bytes],
    threshold_bytes: int = HARD_FRAME_CLAMP_BYTES,
    frame_admission_enabled: bool = False,
    already_handed_off: bool = False,
) -> FrameAdmissionResult:
    """Выбирает проверенные схемы, кодирует их и проверяет размер кадра.

    При несовпадении структуры кодируются исходные инструменты.
    Проверка размера выполняется после единственного вызова кодировщика.
    """
    effective_tools: Sequence[object] = tools
    if compact_mode == "balanced":
        compacted, _ = compact_tool_schemas(tools, mode=compact_mode)
        # Изменённые схемы допускаются только после полной проверки.
        if verify_structural_equivalence(tools, compacted):
            effective_tools = compacted

    encoded = encode_fn(effective_tools)
    return admit_resident_frame(
        encoded,
        threshold_bytes=threshold_bytes,
        enabled=frame_admission_enabled,
        already_handed_off=already_handed_off,
    )
