"""Планирование кадров и автомат одной резидентной доставки без ввода-вывода."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TypedDict, Unpack

from core.context_overflow_wire import OVERFLOW_ERROR_CODE, OVERFLOW_HTTP_STATUS
from core.lossless_contracts import DEFAULT_SAFE_FRAME_BYTES, HARD_FRAME_CLAMP_BYTES, LosslessLimits
from core.lossless_turn_delivery import AckAction, SyntheticAckGate, TurnFramePlan, build_cold_turn_frames
from core.resident_identity import ResidentRequestError


class ResidentDeliveryState(str, Enum):
    PLANNED = "planned"
    LEASED = "leased"
    WRITE_CHUNK = "write_chunk"
    WAIT_ACK = "wait_ack"
    WRITE_FINAL = "write_final"
    STREAM_FINAL = "stream_final"
    COMMITTED = "committed"
    ABORTED = "aborted"


class AbortReason(str, Enum):
    EPOCH_MISMATCH = "epoch_mismatch"
    CANCELLED = "cancelled"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    UNEXPECTED_TOOL = "unexpected_tool"
    UNEXPECTED_EVENT = "unexpected_event"
    ACK_ERROR = "ack_error"
    FINAL_ERROR = "final_error"
    WRITE_ERROR = "write_error"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ResidentDeliveryPlan:
    frames: tuple[bytes, ...] = field(repr=False)
    synthetic_count: int
    chunk_count: int
    total_prompt_bytes: int
    max_frame_bytes: int
    threshold_bytes: int


class _PlanKwargs(TypedDict, total=False):
    threshold_bytes: int | None
    framing_enabled: bool
    tool_emulation: bool
    epoch: int


@dataclass(frozen=True, slots=True)
class DeliveryPlanOptions:
    threshold_bytes: int | None = None
    framing_enabled: bool = True
    tool_emulation: bool = True
    epoch: int = 0

    def effective_limits(self, limits: LosslessLimits) -> LosslessLimits:
        threshold = HARD_FRAME_CLAMP_BYTES
        if self.threshold_bytes is not None:
            threshold = min(self.threshold_bytes, threshold)
        safe = min(threshold, limits.safe_frame_bytes, DEFAULT_SAFE_FRAME_BYTES)
        return replace(limits, safe_frame_bytes=safe, hard_frame_clamp_bytes=threshold)


def _checked_plan(plan: TurnFramePlan, limits: LosslessLimits) -> ResidentDeliveryPlan | None:
    threshold = limits.hard_frame_clamp_bytes
    if not plan.frames or plan.chunk_count > limits.max_chunks:
        return None
    if plan.chunk_count != len(plan.frames) or plan.synthetic_count != plan.chunk_count - 1:
        return None
    if not all(0 < len(frame) <= threshold for frame in plan.frames):
        return None
    return ResidentDeliveryPlan(
        plan.frames, plan.synthetic_count, plan.chunk_count, plan.total_prompt_bytes,
        max(map(len, plan.frames)), threshold,
    )


def plan_resident_delivery(
    prompt: str,
    single_frame_encoder: Callable[[str], bytes],
    *,
    limits: LosslessLimits,
    **kwargs: Unpack[_PlanKwargs],
) -> ResidentDeliveryPlan | None:
    """До аренды слота проверяем весь план, включая завершающий кадр."""
    options = DeliveryPlanOptions(**kwargs)
    effective = options.effective_limits(limits)
    try:
        plan = build_cold_turn_frames(
            prompt,
            single_frame_encoder=single_frame_encoder,
            limits=effective,
            framing_enabled=options.framing_enabled,
            tool_emulation=options.tool_emulation,
            epoch=options.epoch,
        )
    except ResidentRequestError as exc:
        if exc.http_status != OVERFLOW_HTTP_STATUS or exc.code != OVERFLOW_ERROR_CODE:
            raise
        return None
    except ValueError:
        # Чанкер отвергает слишком малый бюджет кадра и превышение max_chunks.
        return None
    return _checked_plan(plan, effective)


class _GuardKwargs(TypedDict, total=False):
    cancelled: bool
    unexpected_tool: bool
    deadline_exceeded: bool


@dataclass(frozen=True, slots=True)
class AckEventGuards:
    cancelled: bool = False
    unexpected_tool: bool = False
    deadline_exceeded: bool = False

    def failure(self, epoch: int, slot_epoch: int) -> AbortReason | None:
        if epoch != slot_epoch:
            return AbortReason.EPOCH_MISMATCH
        if self.cancelled:
            return AbortReason.CANCELLED
        if self.deadline_exceeded:
            return AbortReason.DEADLINE_EXCEEDED
        if self.unexpected_tool:
            return AbortReason.UNEXPECTED_TOOL
        return None


@dataclass(slots=True)
class ResidentChunkFsm:
    """Один слот и один план. После начала записи повторная доставка запрещена."""

    gate: SyntheticAckGate
    slot_epoch: int
    state: ResidentDeliveryState = field(default=ResidentDeliveryState.PLANNED, init=False)
    uncertain_write: bool = field(default=False, init=False)
    frames_written: int = field(default=0, init=False)
    acks_received: int = field(default=0, init=False)
    abort_reason: str = field(default="", init=False)

    def mark_leased(self, epoch: int) -> bool:
        if self.state != ResidentDeliveryState.PLANNED or epoch != self.slot_epoch:
            return False
        self.state = ResidentDeliveryState.LEASED
        return True

    def mark_write_started(self, *, is_final: bool) -> bool:
        if self.state != ResidentDeliveryState.LEASED or self.gate.pending_acks < 0:
            return False
        if is_final != (self.gate.pending_acks == 0):
            return False
        # Фиксируем попытку до обращения к транспорту, даже если запись прервётся.
        self.uncertain_write = True
        self.frames_written += 1
        self.state = ResidentDeliveryState.WRITE_FINAL if is_final else ResidentDeliveryState.WRITE_CHUNK
        return True

    def classify_event(
        self, is_terminal: bool, has_error: bool, *, epoch: int, **flags: Unpack[_GuardKwargs]
    ) -> AckAction:
        failure = AckEventGuards(**flags).failure(epoch, self.slot_epoch)
        if failure is not None:
            self.abort(failure)
            return AckAction.ACK_ERROR
        if self.state not in (
            ResidentDeliveryState.WRITE_CHUNK, ResidentDeliveryState.WAIT_ACK,
            ResidentDeliveryState.WRITE_FINAL, ResidentDeliveryState.STREAM_FINAL,
        ):
            self.abort(AbortReason.UNEXPECTED_EVENT)
            return AckAction.ACK_ERROR
        action = self.gate.feed(is_terminal, has_error)
        if action == AckAction.ACK_CONSUMED:
            self.gate = self.gate.consume_ack()
            self.acks_received += 1
            self.state = ResidentDeliveryState.LEASED
        elif action == AckAction.SUPPRESS_DELTA:
            self.state = ResidentDeliveryState.WAIT_ACK
        elif action == AckAction.ACK_ERROR:
            self.abort(AbortReason.ACK_ERROR)
        elif has_error:
            # Ошибка финального ответа видна потребителю, но ход не фиксируется.
            self.abort(AbortReason.FINAL_ERROR)
        else:
            self.state = ResidentDeliveryState.STREAM_FINAL
        return action

    def commit(self, *, epoch: int) -> bool:
        if self.state != ResidentDeliveryState.STREAM_FINAL or self.gate.pending_acks != 0:
            return False
        if epoch != self.slot_epoch:
            return False
        self.state = ResidentDeliveryState.COMMITTED
        return True

    def abort(self, reason: str) -> None:
        if self.state in (ResidentDeliveryState.COMMITTED, ResidentDeliveryState.ABORTED):
            return
        self.state = ResidentDeliveryState.ABORTED
        try:
            self.abort_reason = AbortReason(reason).value
        except ValueError:
            self.abort_reason = AbortReason.UNKNOWN.value
