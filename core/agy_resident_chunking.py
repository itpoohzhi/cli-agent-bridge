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
    FINAL_TERMINAL = "final_terminal"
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

    def frame_cap(self, max_frame_bytes: int) -> int:
        plan_cap = self.threshold_bytes if type(self.threshold_bytes) is int else 0
        ctx_cap = max_frame_bytes if type(max_frame_bytes) is int else 0
        return max(0, min(ctx_cap, plan_cap, HARD_FRAME_CLAMP_BYTES))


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
        base = min(limits.hard_frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES)
        threshold = base if self.threshold_bytes is None else min(self.threshold_bytes, base)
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


@dataclass(frozen=True, slots=True)
class ResidentChunkState:
    """Один слот и один план. После начала записи повторная доставка запрещена."""

    gate: SyntheticAckGate
    slot_epoch: int
    state: ResidentDeliveryState = ResidentDeliveryState.PLANNED
    uncertain_write: bool = False
    frames_written: int = 0
    acks_received: int = 0
    abort_reason: str = ""
    seen_ack_tokens: tuple[str, ...] = ()
    expected_ack_token: str = ""


@dataclass(frozen=True, slots=True)
class ChunkDeliveryOutcome:
    ok: bool
    uncertain_write: bool
    retire_required: bool
    frames_written: int
    acks_received: int
    abort_reason: str = ""

    @classmethod
    def from_state(cls, state: ResidentChunkState) -> ChunkDeliveryOutcome:
        ok = state.state is ResidentDeliveryState.COMMITTED
        reason = "stale_epoch" if state.abort_reason == AbortReason.EPOCH_MISMATCH else state.abort_reason
        return cls(
            ok=ok, uncertain_write=state.uncertain_write, retire_required=state.uncertain_write and not ok,
            frames_written=state.frames_written, acks_received=state.acks_received, abort_reason=reason,
        )


@dataclass(frozen=True, slots=True)
class ChunkEventInput:
    is_terminal: bool
    has_error: bool
    epoch: int
    cancelled: bool = False
    unexpected_tool: bool = False
    deadline_exceeded: bool = False
    ack_token: str = ""
    require_ack_correlation: bool = True

    def failure(self, slot_epoch: int) -> AbortReason | None:
        if self.epoch != slot_epoch:
            return AbortReason.EPOCH_MISMATCH
        if self.cancelled:
            return AbortReason.CANCELLED
        if self.deadline_exceeded:
            return AbortReason.DEADLINE_EXCEEDED
        if self.unexpected_tool:
            return AbortReason.UNEXPECTED_TOOL
        return None


def abort_delivery(current: ResidentChunkState, reason: str) -> ResidentChunkState:
    if current.state in (ResidentDeliveryState.COMMITTED, ResidentDeliveryState.ABORTED):
        return current
    try:
        normalized = AbortReason(reason).value
    except ValueError:
        normalized = AbortReason.UNKNOWN.value
    return replace(current, state=ResidentDeliveryState.ABORTED, abort_reason=normalized)


def lease_delivery(current: ResidentChunkState, epoch: int) -> tuple[ResidentChunkState, bool]:
    if current.state is not ResidentDeliveryState.PLANNED or epoch != current.slot_epoch:
        return current, False
    return replace(current, state=ResidentDeliveryState.LEASED), True


def start_frame_write(
    current: ResidentChunkState, *, is_final: bool, expected_ack_token: str = "",
) -> tuple[ResidentChunkState, bool]:
    if current.state is not ResidentDeliveryState.LEASED or current.gate.pending_acks < 0:
        return current, False
    if is_final != (current.gate.pending_acks == 0):
        return current, False
    # Фиксируем попытку до обращения к транспорту, даже если запись прервётся.
    state = ResidentDeliveryState.WRITE_FINAL if is_final else ResidentDeliveryState.WRITE_CHUNK
    return replace(
        current, state=state, uncertain_write=True, frames_written=current.frames_written + 1,
        expected_ack_token="" if is_final else expected_ack_token,
    ), True


def _consume_ack(
    current: ResidentChunkState, event: ChunkEventInput,
) -> tuple[ResidentChunkState, AckAction]:
    token = event.ack_token
    expected = current.expected_ack_token
    if (
        (event.require_ack_correlation and (not token or not expected))
        or (expected and token != expected)
        or (token and token in current.seen_ack_tokens)
    ):
        return abort_delivery(current, AbortReason.ACK_ERROR), AckAction.ACK_ERROR
    seen = (*current.seen_ack_tokens, token) if token else current.seen_ack_tokens
    return replace(
        current,
        gate=current.gate.consume_ack(),
        acks_received=current.acks_received + 1,
        state=ResidentDeliveryState.LEASED,
        seen_ack_tokens=seen,
        expected_ack_token="",
    ), AckAction.ACK_CONSUMED


def classify_chunk_event(
    current: ResidentChunkState, event: ChunkEventInput,
) -> tuple[ResidentChunkState, AckAction]:
    failure = event.failure(current.slot_epoch)
    if failure is not None:
        return abort_delivery(current, failure), AckAction.ACK_ERROR
    if current.state not in (
        ResidentDeliveryState.WRITE_CHUNK, ResidentDeliveryState.WAIT_ACK,
        ResidentDeliveryState.WRITE_FINAL, ResidentDeliveryState.STREAM_FINAL,
    ):
        return abort_delivery(current, AbortReason.UNEXPECTED_EVENT), AckAction.ACK_ERROR
    action = current.gate.feed(event.is_terminal, event.has_error)
    if action is AckAction.ACK_CONSUMED:
        return _consume_ack(current, event)
    if action is AckAction.SUPPRESS_DELTA:
        return replace(current, state=ResidentDeliveryState.WAIT_ACK), action
    if action is AckAction.ACK_ERROR:
        return abort_delivery(current, AbortReason.ACK_ERROR), action
    if event.has_error:
        # Ошибка финального ответа видна потребителю, но ход не фиксируется.
        return abort_delivery(current, AbortReason.FINAL_ERROR), action
    state = ResidentDeliveryState.FINAL_TERMINAL if event.is_terminal else ResidentDeliveryState.STREAM_FINAL
    return replace(current, state=state), action


def commit_delivery(current: ResidentChunkState, *, epoch: int) -> tuple[ResidentChunkState, bool]:
    if current.state is not ResidentDeliveryState.FINAL_TERMINAL or current.gate.pending_acks != 0:
        return current, False
    if epoch != current.slot_epoch:
        return current, False
    return replace(current, state=ResidentDeliveryState.COMMITTED), True
