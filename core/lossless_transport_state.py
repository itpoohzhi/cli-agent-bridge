"""Чистая неизменяемая FSM состояния одной multi-chunk передачи (F-FSM-I1)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Final

MAX_OUTSTANDING_ACK: Final[int] = 1
PER_CHUNK_ACK_BUDGET_S: Final[float] = 8.0
DEFAULT_CHUNK_ACK_TIMEOUT_S: Final[float] = 120.0
MAX_FRAME_BUFFER_COUNT: Final[int] = 2


class TransferPhase(str, Enum):
    """Фаза конечного автомата одной multi-chunk передачи."""

    IDLE = "idle"
    WRITING_FRAME = "writing_frame"
    AWAITING_ACK = "awaiting_ack"
    COMPLETED = "completed"
    FAILED_TRANSPORT = "failed_transport"
    ABORTED = "aborted"


TERMINAL_PHASES: Final[frozenset[TransferPhase]] = frozenset(
    (
        TransferPhase.COMPLETED,
        TransferPhase.FAILED_TRANSPORT,
        TransferPhase.ABORTED,
    )
)


def compute_transport_wait_budget_s(
    total_frames: int,
    per_chunk_s: float = PER_CHUNK_ACK_BUDGET_S,
) -> float:
    """Вычисляет суммарный бюджет ожидания ACK для multi-chunk передачи."""
    if not math.isfinite(per_chunk_s) or per_chunk_s < 0.0:
        raise ValueError("per_chunk_s must be a finite non-negative number")
    return float(per_chunk_s) * float(max(1, total_frames))


def compute_transport_upper_bound_s(
    total_frames: int,
    *,
    per_chunk_s: float = PER_CHUNK_ACK_BUDGET_S,
    ack_timeout_s: float = DEFAULT_CHUNK_ACK_TIMEOUT_S,
) -> float:
    """Вычисляет верхнюю оценку длительности передачи с учётом таймаута ACK."""
    if not math.isfinite(ack_timeout_s) or ack_timeout_s < 0.0:
        raise ValueError("ack_timeout_s must be a finite non-negative number")
    return compute_transport_wait_budget_s(total_frames, per_chunk_s) + float(
        ack_timeout_s
    )


def compute_max_working_buffer_bytes(
    safe_frame_bytes: int,
    *,
    max_frame_buffers: int = MAX_FRAME_BUFFER_COUNT,
) -> int:
    """Вычисляет максимальный размер рабочего буфера передачи в байтах."""
    if safe_frame_bytes < 0:
        raise ValueError("safe_frame_bytes must be non-negative")
    if max_frame_buffers < 1:
        raise ValueError("max_frame_buffers must be at least 1")
    return max_frame_buffers * safe_frame_bytes


@dataclass(frozen=True, slots=True)
class TransferSnapshot:
    """Неизменяемый снимок состояния одной multi-chunk передачи."""

    phase: TransferPhase
    total_frames: int
    frames_acked: int
    outstanding_acks: int
    delivered_bytes: int
    accumulated_wait_s: float
    max_buffer_bytes: int
    abort_reason: str = ""

    def __post_init__(self) -> None:
        """Проверяет базовые числовые инварианты снимка состояния."""
        counters = (
            self.total_frames,
            self.frames_acked,
            self.outstanding_acks,
            self.delivered_bytes,
            self.max_buffer_bytes,
        )
        if any(value < 0 for value in counters):
            raise ValueError("TransferSnapshot counters must be non-negative")
        if not math.isfinite(self.accumulated_wait_s) or self.accumulated_wait_s < 0.0:
            raise ValueError("accumulated_wait_s must be finite and non-negative")

    @property
    def is_terminal(self) -> bool:
        """Возвращает True, если передача находится в терминальной фазе."""
        return self.phase in TERMINAL_PHASES

    @property
    def remaining_frames(self) -> int:
        """Возвращает число кадров, ещё не подтверждённых принимающей стороной."""
        return max(0, self.total_frames - self.frames_acked)

    @classmethod
    def initial(
        cls,
        total_frames: int,
        safe_frame_bytes: int,
        *,
        max_frame_buffers: int = MAX_FRAME_BUFFER_COUNT,
    ) -> TransferSnapshot:
        """Создаёт начальный снимок передачи в фазе IDLE."""
        return cls(
            phase=TransferPhase.IDLE,
            total_frames=total_frames,
            frames_acked=0,
            outstanding_acks=0,
            delivered_bytes=0,
            accumulated_wait_s=0.0,
            max_buffer_bytes=compute_max_working_buffer_bytes(
                safe_frame_bytes,
                max_frame_buffers=max_frame_buffers,
            ),
        )


__all__ = (
    "DEFAULT_CHUNK_ACK_TIMEOUT_S",
    "MAX_FRAME_BUFFER_COUNT",
    "MAX_OUTSTANDING_ACK",
    "PER_CHUNK_ACK_BUDGET_S",
    "TERMINAL_PHASES",
    "TransferPhase",
    "TransferSnapshot",
    "compute_max_working_buffer_bytes",
    "compute_transport_upper_bound_s",
    "compute_transport_wait_budget_s",
)
