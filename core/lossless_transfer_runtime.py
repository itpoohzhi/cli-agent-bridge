"""Потокобезопасный рантайм ограниченной бесшовной передачи фреймов (W2B)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from core.lossless_admission_policy import (
    AdmissionDecision,
    AdmissionInput,
    AdmissionVerdict,
    decide_lossless_admission,
)
from core.lossless_frame_plan import FramePlan
from core.lossless_transfer_policy import (
    TransferEvent,
    can_start_next_frame,
    is_bounded_lossless_transfer_enabled,
    step_transfer,
)
from core.lossless_transport_state import (
    DEFAULT_CHUNK_ACK_TIMEOUT_S,
    MAX_FRAME_BUFFER_COUNT,
    MAX_OUTSTANDING_ACK,
    PER_CHUNK_ACK_BUDGET_S,
    TransferPhase,
    TransferSnapshot,
    compute_transport_upper_bound_s,
)
from core.resident_capacity_envelope import (
    BUSY_HTTP_STATUS,
    CAPACITY_REVISION_HEADER,
    PRECONDITION_HTTP_STATUS,
    build_busy_error_wire,
    build_precondition_error_wire,
)

__all__ = [
    "LosslessTransferCoordinator",
    "TransferCounters",
    "build_rejection_payload",
    "extract_expected_capacity_revision",
    "get_default_transfer_coordinator",
    "is_bounded_lossless_transfer_enabled",
    "reset_default_transfer_coordinator",
]

_TERMINAL_PHASE_NAMES: frozenset[str] = frozenset(
    {"COMPLETED", "ABORTED", "FAILED", "CANCELLED", "TIMED_OUT"}
)
_DEFAULT_LOCK = threading.Lock()
_DEFAULT_COORDINATOR: LosslessTransferCoordinator | None = None


def _resolve_event(name: str, fallback: TransferEvent) -> TransferEvent:
    member = TransferEvent.__members__.get(name)
    return member if member is not None else fallback


def _initial_phase() -> TransferPhase:
    for name in ("IDLE", "INIT", "READY"):
        member = TransferPhase.__members__.get(name)
        if member is not None:
            return member
    return next(iter(TransferPhase))


def _completed_phase() -> TransferPhase:
    return TransferPhase.__members__.get("COMPLETED") or next(iter(TransferPhase))


def _is_terminal_snapshot(snapshot: TransferSnapshot) -> bool:
    flag = getattr(snapshot, "is_terminal", None)
    if isinstance(flag, bool):
        return flag
    return snapshot.phase.name in _TERMINAL_PHASE_NAMES


def _is_completed_snapshot(snapshot: TransferSnapshot) -> bool:
    return snapshot.phase.name == "COMPLETED"


def extract_expected_capacity_revision(headers: Mapping[str, str] | None) -> str | None:
    """Извлечь и очистить ``X-Bridge-Capacity-Revision`` без учёта регистра."""
    if not headers:
        return None
    target = CAPACITY_REVISION_HEADER.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            text = str(value).strip()
            return text or None
    return None


@dataclass(frozen=True, slots=True)
class TransferCounters:
    """Неизменяемый снимок счётчиков координатора передачи фреймов."""

    active_transfers: int = 0
    admitted_total: int = 0
    busy_rejected_total: int = 0
    precondition_rejected_total: int = 0
    capacity_rejected_total: int = 0
    aborted_total: int = 0
    completed_total: int = 0


class LosslessTransferCoordinator:
    """Координатор допуска и ограниченного цикла доставки фреймов (anti-HoL)."""

    def __init__(self, max_multi_chunk_concurrency: int = 1) -> None:
        if max_multi_chunk_concurrency < 1:
            raise ValueError("max_multi_chunk_concurrency must be >= 1")
        self._lock = threading.Lock()
        self._max_multi_chunk_concurrency = max_multi_chunk_concurrency
        self._active_multi_chunk: int = 0
        self._admitted_total: int = 0
        self._busy_rejected_total: int = 0
        self._precondition_rejected_total: int = 0
        self._capacity_rejected_total: int = 0
        self._aborted_total: int = 0
        self._completed_total: int = 0

    @property
    def max_multi_chunk_concurrency(self) -> int:
        """Максимальное число одновременных многочанк-передач."""
        return self._max_multi_chunk_concurrency

    @property
    def active_transfers(self) -> int:
        """Текущее число активных многочанк-передач (O(1) под блокировкой)."""
        with self._lock:
            return self._active_multi_chunk

    def counters_snapshot(self) -> TransferCounters:
        """Вернуть неизменяемый снимок счётчиков (O(1) под блокировкой)."""
        with self._lock:
            return TransferCounters(
                active_transfers=self._active_multi_chunk,
                admitted_total=self._admitted_total,
                busy_rejected_total=self._busy_rejected_total,
                precondition_rejected_total=self._precondition_rejected_total,
                capacity_rejected_total=self._capacity_rejected_total,
                aborted_total=self._aborted_total,
                completed_total=self._completed_total,
            )

    def reset(self) -> None:
        """Сбросить внутреннее состояние координатора для изоляции тестов."""
        with self._lock:
            self._active_multi_chunk = 0
            self._admitted_total = 0
            self._busy_rejected_total = 0
            self._precondition_rejected_total = 0
            self._capacity_rejected_total = 0
            self._aborted_total = 0
            self._completed_total = 0

    def _record_decision(self, decision: AdmissionDecision) -> None:
        verdict = decision.verdict
        with self._lock:
            if verdict == AdmissionVerdict.REJECT_BUSY:
                self._busy_rejected_total += 1
            elif verdict == AdmissionVerdict.REJECT_PRECONDITION:
                self._precondition_rejected_total += 1
            elif (
                getattr(decision, "allowed", False)
                or getattr(decision, "admitted", False)
                or (
                    getattr(decision, "http_status", 0) in (0, 200)
                    and not verdict.name.startswith("REJECT")
                )
            ):
                self._admitted_total += 1
            else:
                self._capacity_rejected_total += 1

    def _record_outcome(self, snapshot: TransferSnapshot) -> None:
        with self._lock:
            if _is_completed_snapshot(snapshot):
                self._completed_total += 1
            else:
                self._aborted_total += 1

    def evaluate_admission(
        self,
        plan: FramePlan,
        *,
        config_revision: str,
        expected_revision: str | None = None,
        chunking_enabled: bool = True,
        admission_slot_available: bool = True,
    ) -> AdmissionDecision:
        """Оценить допуск запроса с учётом занятости многочанк-слота (anti-HoL)."""
        with self._lock:
            multi_busy = self._active_multi_chunk >= self._max_multi_chunk_concurrency
        decision = decide_lossless_admission(
            AdmissionInput(
                plan=plan,
                config_revision=config_revision,
                expected_revision=expected_revision,
                chunking_enabled=chunking_enabled,
                admission_slot_available=admission_slot_available,
                multi_chunk_transfer_active=multi_busy,
            )
        )
        self._record_decision(decision)
        return decision

    @contextmanager
    def multi_chunk_slot(self, plan: FramePlan) -> Iterator[bool]:
        """Неблокирующий слот многочанк-передачи без очереди (anti-HoL)."""
        if not plan.is_multi_chunk:
            yield True
            return
        with self._lock:
            if self._active_multi_chunk >= self._max_multi_chunk_concurrency:
                acquired = False
            else:
                self._active_multi_chunk += 1
                acquired = True
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            with self._lock:
                self._active_multi_chunk = max(0, self._active_multi_chunk - 1)

    def _drive_one_frame(
        self,
        snap: TransferSnapshot,
        frame: bytes,
        frame_index: int,
        *,
        safe_frame_bytes: int,
        write_frame: Callable[[bytes], int],
        await_ack: Callable[[int, float], float],
        is_cancelled: Callable[[], bool] | None,
        ack_timeout_s: float,
    ) -> TransferSnapshot:
        """Прогнать один фрейм через BEGIN_FRAME -> FRAME_WRITTEN -> ACK_RECEIVED."""
        cancel_ev = _resolve_event(
            "CANCELLED", _resolve_event("CANCEL", TransferEvent.IO_ERROR)
        )
        if is_cancelled is not None and is_cancelled():
            return step_transfer(snap, cancel_ev)
        if len(frame) > safe_frame_bytes or not can_start_next_frame(snap):
            return step_transfer(snap, TransferEvent.IO_ERROR)
        if int(getattr(snap, "outstanding_ack", 0)) >= MAX_OUTSTANDING_ACK:
            return step_transfer(snap, TransferEvent.IO_ERROR)
        window: list[bytes] = [frame]
        if len(window) > MAX_FRAME_BUFFER_COUNT:
            window.clear()
            return step_transfer(snap, TransferEvent.IO_ERROR)
        try:
            snap = step_transfer(snap, TransferEvent.BEGIN_FRAME)
            written = write_frame(window[0])
            if written < 0:
                raise OSError("write_frame returned negative byte count")
            snap = step_transfer(snap, TransferEvent.FRAME_WRITTEN)
            if is_cancelled is not None and is_cancelled():
                return step_transfer(snap, cancel_ev)
            elapsed = await_ack(frame_index, ack_timeout_s)
            if elapsed < 0:
                raise TimeoutError("await_ack returned negative elapsed time")
            return step_transfer(snap, TransferEvent.ACK_RECEIVED)
        except TimeoutError:
            return step_transfer(snap, TransferEvent.WAIT_TIMEOUT)
        except OSError:
            return step_transfer(snap, TransferEvent.IO_ERROR)
        finally:
            window.clear()

    def run_bounded_frame_loop(
        self,
        frames: Sequence[bytes],
        *,
        safe_frame_bytes: int,
        write_frame: Callable[[bytes], int],
        await_ack: Callable[[int, float], float],
        is_cancelled: Callable[[], bool] | None = None,
        per_chunk_s: float = PER_CHUNK_ACK_BUDGET_S,
        ack_timeout_s: float = DEFAULT_CHUNK_ACK_TIMEOUT_S,
    ) -> TransferSnapshot:
        """Прогнать последовательность фреймов через ограниченный цикл с <=1 ACK."""
        if safe_frame_bytes <= 0:
            raise ValueError("safe_frame_bytes must be > 0")
        if per_chunk_s <= 0 or ack_timeout_s <= 0:
            raise ValueError("timeout budgets must be > 0")
        total_frames = len(frames)
        if total_frames == 0:
            snap = TransferSnapshot(phase=_completed_phase(), total_frames=0)
            self._record_outcome(snap)
            return snap
        _ = compute_transport_upper_bound_s(total_frames, per_chunk_s)
        snap = TransferSnapshot(phase=_initial_phase(), total_frames=total_frames)
        for frame_index in range(total_frames):
            snap = self._drive_one_frame(
                snap,
                frames[frame_index],
                frame_index,
                safe_frame_bytes=safe_frame_bytes,
                write_frame=write_frame,
                await_ack=await_ack,
                is_cancelled=is_cancelled,
                ack_timeout_s=ack_timeout_s,
            )
            if _is_terminal_snapshot(snap):
                break
        self._record_outcome(snap)
        return snap

    @staticmethod
    def build_rejection_payload(
        decision: AdmissionDecision,
        *,
        expected_revision: str | None = None,
    ) -> tuple[int, dict[str, object]] | None:
        """Сформировать ``(http_status, wire_payload)`` для отказа допуска."""
        if decision.verdict == AdmissionVerdict.REJECT_BUSY:
            return (BUSY_HTTP_STATUS, dict(build_busy_error_wire(decision.reason)))
        if decision.verdict == AdmissionVerdict.REJECT_PRECONDITION:
            wire = build_precondition_error_wire(
                expected_revision or "missing", decision.config_revision
            )
            return (PRECONDITION_HTTP_STATUS, dict(wire))
        return None


build_rejection_payload = LosslessTransferCoordinator.build_rejection_payload


def get_default_transfer_coordinator() -> LosslessTransferCoordinator:
    """Лениво создать и вернуть процессный координатор передачи фреймов."""
    global _DEFAULT_COORDINATOR
    with _DEFAULT_LOCK:
        if _DEFAULT_COORDINATOR is None:
            _DEFAULT_COORDINATOR = LosslessTransferCoordinator()
        return _DEFAULT_COORDINATOR


def reset_default_transfer_coordinator() -> None:
    """Сбросить процессный синглтон координатора (для изоляции тестов)."""
    global _DEFAULT_COORDINATOR
    with _DEFAULT_LOCK:
        if _DEFAULT_COORDINATOR is not None:
            _DEFAULT_COORDINATOR.reset()
        _DEFAULT_COORDINATOR = None
