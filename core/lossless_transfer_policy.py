"""Чистые policy-функции переходов и допуска кадров multi-chunk передачи."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace
from enum import Enum
from typing import Final

from core.lossless_transport_state import (
    MAX_OUTSTANDING_ACK,
    PER_CHUNK_ACK_BUDGET_S,
    TERMINAL_PHASES,
    TransferPhase,
    TransferSnapshot,
    compute_transport_wait_budget_s,
)

BOUNDED_LOSSLESS_TRANSFER_ENV_KEY: Final[str] = (
    "BRIDGE_BOUNDED_LOSSLESS_TRANSFER_ENABLED"
)
BOUNDED_LOSSLESS_TRANSFER_CFG_KEY: Final[str] = "bounded_lossless_transfer_enabled"

_DYNAMIC_FLAG_KEYS: Final[tuple[str, ...]] = (
    BOUNDED_LOSSLESS_TRANSFER_ENV_KEY,
    BOUNDED_LOSSLESS_TRANSFER_CFG_KEY,
)
_TRUTHY_VALUES: Final[frozenset[str]] = frozenset(("1", "true", "yes", "on"))
_FALSY_VALUES: Final[frozenset[str]] = frozenset(("0", "false", "no", "off"))
_NON_TERMINAL_PHASES: Final[frozenset[TransferPhase]] = frozenset(
    (
        TransferPhase.IDLE,
        TransferPhase.WRITING_FRAME,
        TransferPhase.AWAITING_ACK,
    )
)


class InvalidTransferTransitionError(ValueError):
    """Исключение при недопустимом переходе конечного автомата передачи."""


class TransferEvent(str, Enum):
    """Событие перехода конечного автомата multi-chunk передачи."""

    BEGIN_FRAME = "begin_frame"
    FRAME_WRITTEN = "frame_written"
    ACK_RECEIVED = "ack_received"
    WAIT_TIMEOUT = "wait_timeout"
    CLIENT_ABORT = "client_abort"
    IO_ERROR = "io_error"


_FAILURE_EVENTS: Final[frozenset[TransferEvent]] = frozenset(
    (TransferEvent.WAIT_TIMEOUT, TransferEvent.IO_ERROR)
)


def can_start_next_frame(
    snap: TransferSnapshot,
    *,
    per_chunk_s: float = PER_CHUNK_ACK_BUDGET_S,
    max_outstanding_ack: int = MAX_OUTSTANDING_ACK,
) -> tuple[bool, str]:
    """Проверяет, разрешено ли начинать отправку следующего кадра."""
    if max_outstanding_ack < 1:
        raise ValueError("max_outstanding_ack must be at least 1")
    wait_budget_s = compute_transport_wait_budget_s(snap.total_frames, per_chunk_s)
    if snap.phase in TERMINAL_PHASES:
        return (False, f"terminal_phase:{snap.phase.value}")
    if snap.outstanding_acks >= max_outstanding_ack:
        return (False, "outstanding_ack_limit")
    if snap.accumulated_wait_s >= wait_budget_s:
        return (False, "wait_budget_exhausted")
    if snap.phase is not TransferPhase.IDLE:
        return (False, f"invalid_phase:{snap.phase.value}")
    if snap.frames_acked >= snap.total_frames:
        return (False, "all_frames_acked")
    return (True, "")


def _validate_deltas(delta_bytes: int, delta_wait_s: float) -> None:
    """Проверяет корректность приращений байтов и времени ожидания."""
    if delta_bytes < 0:
        raise ValueError("delta_bytes must be non-negative")
    if not math.isfinite(delta_wait_s) or delta_wait_s < 0.0:
        raise ValueError("delta_wait_s must be finite and non-negative")


def _step_begin_frame(
    snap: TransferSnapshot,
    delta_bytes: int,
    delta_wait_s: float,
) -> TransferSnapshot:
    """Выполняет переход IDLE -> WRITING_FRAME по событию BEGIN_FRAME."""
    if snap.phase is not TransferPhase.IDLE:
        raise InvalidTransferTransitionError(
            f"Cannot begin frame from phase {snap.phase.value}"
        )
    if snap.outstanding_acks >= MAX_OUTSTANDING_ACK:
        raise InvalidTransferTransitionError(
            "Cannot begin frame while an ACK is still outstanding"
        )
    if snap.frames_acked >= snap.total_frames:
        raise InvalidTransferTransitionError(
            "Cannot begin frame when all frames are already acknowledged"
        )
    return replace(
        snap,
        phase=TransferPhase.WRITING_FRAME,
        delivered_bytes=snap.delivered_bytes + delta_bytes,
        accumulated_wait_s=snap.accumulated_wait_s + delta_wait_s,
    )


def _step_frame_written(
    snap: TransferSnapshot,
    delta_bytes: int,
    delta_wait_s: float,
) -> TransferSnapshot:
    """Выполняет переход WRITING_FRAME -> AWAITING_ACK по событию FRAME_WRITTEN."""
    if snap.phase is not TransferPhase.WRITING_FRAME:
        raise InvalidTransferTransitionError(
            f"Cannot mark frame written from phase {snap.phase.value}"
        )
    if snap.outstanding_acks >= MAX_OUTSTANDING_ACK:
        raise InvalidTransferTransitionError(
            "Outstanding ACK limit already reached"
        )
    return replace(
        snap,
        phase=TransferPhase.AWAITING_ACK,
        outstanding_acks=snap.outstanding_acks + 1,
        delivered_bytes=snap.delivered_bytes + delta_bytes,
        accumulated_wait_s=snap.accumulated_wait_s + delta_wait_s,
    )


def _step_ack_received(
    snap: TransferSnapshot,
    delta_bytes: int,
    delta_wait_s: float,
) -> TransferSnapshot:
    """Выполняет переход AWAITING_ACK -> IDLE|COMPLETED по событию ACK_RECEIVED."""
    if snap.phase is not TransferPhase.AWAITING_ACK:
        raise InvalidTransferTransitionError(
            f"Cannot accept ACK from phase {snap.phase.value}"
        )
    next_acked = snap.frames_acked + 1
    next_phase = (
        TransferPhase.COMPLETED
        if next_acked >= snap.total_frames
        else TransferPhase.IDLE
    )
    return replace(
        snap,
        phase=next_phase,
        frames_acked=next_acked,
        outstanding_acks=max(0, snap.outstanding_acks - 1),
        delivered_bytes=snap.delivered_bytes + delta_bytes,
        accumulated_wait_s=snap.accumulated_wait_s + delta_wait_s,
    )


def _step_failure(
    snap: TransferSnapshot,
    event: TransferEvent,
    delta_bytes: int,
    delta_wait_s: float,
    reason: str,
) -> TransferSnapshot:
    """Переводит активную передачу в FAILED_TRANSPORT при таймауте или I/O сбое."""
    if snap.phase not in _NON_TERMINAL_PHASES:
        raise InvalidTransferTransitionError(
            f"Cannot apply {event.value} from terminal phase {snap.phase.value}"
        )
    return replace(
        snap,
        phase=TransferPhase.FAILED_TRANSPORT,
        delivered_bytes=snap.delivered_bytes + delta_bytes,
        accumulated_wait_s=snap.accumulated_wait_s + delta_wait_s,
        abort_reason=reason or event.value,
    )


def _step_abort(
    snap: TransferSnapshot,
    delta_bytes: int,
    delta_wait_s: float,
    reason: str,
) -> TransferSnapshot:
    """Переводит передачу в ABORTED; повторный abort идемпотентен без исключения."""
    if snap.phase is TransferPhase.ABORTED:
        return snap
    if snap.phase not in _NON_TERMINAL_PHASES:
        raise InvalidTransferTransitionError(
            f"Cannot abort transfer from terminal phase {snap.phase.value}"
        )
    return replace(
        snap,
        phase=TransferPhase.ABORTED,
        delivered_bytes=snap.delivered_bytes + delta_bytes,
        accumulated_wait_s=snap.accumulated_wait_s + delta_wait_s,
        abort_reason=reason or TransferEvent.CLIENT_ABORT.value,
    )


def step_transfer(
    snap: TransferSnapshot,
    event: TransferEvent,
    *,
    delta_bytes: int = 0,
    delta_wait_s: float = 0.0,
    reason: str = "",
) -> TransferSnapshot:
    """Выполняет строгий детерминированный переход состояния передачи."""
    _validate_deltas(delta_bytes, delta_wait_s)
    if event is TransferEvent.CLIENT_ABORT:
        return _step_abort(snap, delta_bytes, delta_wait_s, reason)
    if event in _FAILURE_EVENTS:
        return _step_failure(snap, event, delta_bytes, delta_wait_s, reason)
    if event is TransferEvent.BEGIN_FRAME:
        return _step_begin_frame(snap, delta_bytes, delta_wait_s)
    if event is TransferEvent.FRAME_WRITTEN:
        return _step_frame_written(snap, delta_bytes, delta_wait_s)
    if event is TransferEvent.ACK_RECEIVED:
        return _step_ack_received(snap, delta_bytes, delta_wait_s)
    raise InvalidTransferTransitionError(f"Unsupported transfer event: {event!r}")


def _parse_flag_value(raw: object) -> bool | None:
    """Преобразует булево, числовое или строковое значение флага в bool."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        if raw in (0, 1):
            return bool(raw)
        return None
    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized in _TRUTHY_VALUES:
            return True
        if normalized in _FALSY_VALUES:
            return False
    return None


def _read_dynamic_flag(dynamic_cfg: Mapping[str, object] | None) -> bool | None:
    """Извлекает явное переопределение флага из динамической конфигурации."""
    if dynamic_cfg is None:
        return None
    for key in _DYNAMIC_FLAG_KEYS:
        if key in dynamic_cfg:
            parsed = _parse_flag_value(dynamic_cfg[key])
            if parsed is not None:
                return parsed
    return None


def is_bounded_lossless_transfer_enabled(
    env: Mapping[str, str],
    dynamic_cfg: Mapping[str, object] | None = None,
) -> bool:
    """Возвращает активность BRIDGE_BOUNDED_LOSSLESS_TRANSFER_ENABLED (default False)."""
    dynamic_override = _read_dynamic_flag(dynamic_cfg)
    if dynamic_override is not None:
        return dynamic_override
    env_parsed = _parse_flag_value(env.get(BOUNDED_LOSSLESS_TRANSFER_ENV_KEY))
    return env_parsed if env_parsed is not None else False


__all__ = (
    "BOUNDED_LOSSLESS_TRANSFER_CFG_KEY",
    "BOUNDED_LOSSLESS_TRANSFER_ENV_KEY",
    "InvalidTransferTransitionError",
    "TransferEvent",
    "can_start_next_frame",
    "is_bounded_lossless_transfer_enabled",
    "step_transfer",
)
