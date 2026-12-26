"""Pure transitions for SQLite reasoning snapshots and delivery barriers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Final


# Keep related transition value declarations together.
# fmt: off
class FsmPhase(str, Enum):
    IDLE = "idle"
    ARMED = "armed"
    STREAMING = "streaming"
    DRAINING = "draining"
    DRAINED = "drained"
    CLOSED = "closed"
    DISABLED = "disabled"

class ReasoningSourceMode(str, Enum):
    SQLITE = "sqlite"
    STDOUT_LEGACY = "stdout_legacy"

@dataclass(frozen=True, slots=True)
class FsmConfig:
    max_turn_bytes: int = 2_097_152
    idle_timeout_s: float = 900.0
    safety_cap_deadline_s: float | None = None

@dataclass(frozen=True, slots=True)
class StepDelta:
    idx: int
    status: int
    text: str
    text_byte_len: int

@dataclass(frozen=True, slots=True)
class InitializeTurn:
    sqlite_enabled: bool
    source_mode: ReasoningSourceMode | None = None

@dataclass(frozen=True, slots=True)
class BindAnchor:
    generation: int
    watermark: int
    source_provenance: str

@dataclass(frozen=True, slots=True)
class BeginSyntheticAck: ...
@dataclass(frozen=True, slots=True)
class CompleteSyntheticAck:
    generation: int
    new_watermark: int

@dataclass(frozen=True, slots=True)
class ApplySnapshot:
    generation: int
    steps: tuple[StepDelta, ...]
    now_s: float

@dataclass(frozen=True, slots=True)
class DisableMidTurn: ...

@dataclass(frozen=True, slots=True)
class BeginFinalDrain: ...
@dataclass(frozen=True, slots=True)
class MarkContentObserved: ...
@dataclass(frozen=True, slots=True)
class FinishFinalDrain: ...

@dataclass(frozen=True, slots=True)
class CancelOrDisconnect:
    reason: str
ReasoningEvent = (
    InitializeTurn | BindAnchor | BeginSyntheticAck | CompleteSyntheticAck | ApplySnapshot
    | DisableMidTurn | BeginFinalDrain | MarkContentObserved
    | FinishFinalDrain | CancelOrDisconnect
)

@dataclass(frozen=True, slots=True)
class CommitReasoningDelivery:
    idx: int
    generation: int
@dataclass(frozen=True, slots=True)
class EmitReasoningDelta:
    idx: int
    text: str
    generation: int
    is_first_commit: bool

@dataclass(frozen=True, slots=True)
class ExtendSlidingWindow:
    new_deadline_s: float

@dataclass(frozen=True, slots=True)
class StopPollingEffect:
    reason: str
@dataclass(frozen=True, slots=True)
class DropSnapshotEffect:
    reason: str
FsmEffect = (
    CommitReasoningDelivery | EmitReasoningDelta | ExtendSlidingWindow
    | StopPollingEffect | DropSnapshotEffect
)

_TERMINAL: Final = (FsmPhase.DRAINED, FsmPhase.CLOSED, FsmPhase.DISABLED)
_EMPTY: Final[MappingProxyType[int, str]] = MappingProxyType({})

@dataclass(frozen=True, slots=True)
class ReasoningFsmState:
    phase: FsmPhase = FsmPhase.IDLE
    source_mode: ReasoningSourceMode | None = None
    generation: int = -1
    watermark: int = 0
    source_provenance: str | None = None
    in_synthetic_ack: bool = False
    emitted_texts: MappingProxyType[int, str] = field(default_factory=lambda: _EMPTY)
    total_emitted_bytes: int = 0

_Result = tuple[ReasoningFsmState, tuple[FsmEffect, ...]]
# fmt: on


def _stop(state: ReasoningFsmState, phase: FsmPhase, reason: str) -> _Result:
    state = replace(state, phase=phase, in_synthetic_ack=False, emitted_texts=_EMPTY)
    return state, (StopPollingEffect(reason),)


def _anchor(
    state: ReasoningFsmState, gen: int, watermark: int, source: str | None
) -> ReasoningFsmState:
    floor = max(state.watermark, watermark)
    state = replace(state, generation=gen, source_provenance=source)
    state = replace(state, in_synthetic_ack=False)
    if floor == state.watermark:
        return state
    texts = {idx: text for idx, text in state.emitted_texts.items() if idx >= floor}
    return replace(state, watermark=floor, emitted_texts=MappingProxyType(texts))


def _emit(out: list[FsmEffect], idx: int, text: str, gen: int, first: bool) -> None:
    if first:
        out.append(CommitReasoningDelivery(idx, gen))
    out.append(EmitReasoningDelta(idx, text, gen, first))


def _deadline(now: float, cfg: FsmConfig) -> float:
    deadline = now + cfg.idle_timeout_s
    cap = cfg.safety_cap_deadline_s
    return deadline if cap is None else min(deadline, cap)


def _accept(state: ReasoningFsmState, snap: ApplySnapshot, cfg: FsmConfig) -> _Result:
    effects: list[FsmEffect] = []
    updates: dict[int, str] = {}
    total = state.total_emitted_bytes
    for step in snap.steps:
        idx = step.idx
        if idx < state.watermark or step.status not in (8, 3):
            continue
        prefix = updates.get(idx, state.emitted_texts.get(idx, ""))
        if not step.text.startswith(prefix):
            effects.append(DropSnapshotEffect("prefix_mismatch"))
            continue
        if step.text == prefix:
            continue
        remaining = cfg.max_turn_bytes - total
        raw = step.text[len(prefix) :].encode()
        delta = raw[:remaining].decode("utf-8", "ignore")
        if delta:
            _emit(effects, idx, delta, snap.generation, total == 0)
            updates[idx] = prefix + delta
            total += len(delta.encode())
        if len(raw) >= remaining:
            state = replace(state, total_emitted_bytes=total)
            stopped, stop = _stop(state, FsmPhase.DRAINED, "turn_cap_reached")
            return stopped, (*effects, *stop)
    if not updates:
        return state, tuple(effects)
    phase = FsmPhase.STREAMING if state.phase is FsmPhase.ARMED else state.phase
    texts = MappingProxyType(state.emitted_texts | updates)
    state = replace(state, phase=phase, emitted_texts=texts, total_emitted_bytes=total)
    effects.append(ExtendSlidingWindow(_deadline(snap.now_s, cfg)))
    return state, tuple(effects)


def _snapshot(state: ReasoningFsmState, snap: ApplySnapshot, cfg: FsmConfig) -> _Result:
    phase = state.phase
    if phase is FsmPhase.DISABLED:
        return state, (DropSnapshotEffect("disabled"),)
    if phase in _TERMINAL or phase is FsmPhase.IDLE:
        return state, (DropSnapshotEffect("terminal_barrier"),)
    if state.in_synthetic_ack:
        return state, (DropSnapshotEffect("in_ack"),)
    if state.source_provenance is None or snap.generation != state.generation:
        return state, (DropSnapshotEffect("stale_generation"),)
    cap = cfg.safety_cap_deadline_s
    if cap is not None and snap.now_s >= cap:
        return _stop(state, FsmPhase.DRAINED, "safety_cap_reached")
    if state.total_emitted_bytes >= cfg.max_turn_bytes:
        return _stop(state, FsmPhase.DRAINED, "turn_cap_reached")
    return _accept(state, snap, cfg)


def _advance(state: ReasoningFsmState, event: ReasoningEvent) -> ReasoningFsmState:
    ack = state.in_synthetic_ack
    generation = state.generation
    match event:
        case BeginFinalDrain():
            return replace(state, phase=FsmPhase.DRAINING)
        case BeginSyntheticAck():
            return replace(state, in_synthetic_ack=True)
        case CompleteSyntheticAck(gen, floor) if ack and gen > generation:
            return _anchor(state, gen, floor, state.source_provenance)
        case BindAnchor(gen, floor, source) if not ack and gen >= max(0, generation):
            return _anchor(state, gen, floor, source)
    return state


def _initialize(state: ReasoningFsmState, event: InitializeTurn) -> _Result:
    sqlite, legacy = ReasoningSourceMode.SQLITE, ReasoningSourceMode.STDOUT_LEGACY
    mode = event.source_mode or (sqlite if event.sqlite_enabled else legacy)
    state = replace(state, source_mode=mode)
    if event.sqlite_enabled and mode is sqlite:
        return replace(state, phase=FsmPhase.ARMED), ()
    return _stop(state, FsmPhase.DISABLED, "disabled")


def step_reasoning_fsm(
    state: ReasoningFsmState, event: ReasoningEvent, config: FsmConfig = FsmConfig()
) -> _Result:
    """The caller validates anchor provenance and bounds the final read."""
    phase = state.phase
    if isinstance(event, ApplySnapshot):
        return _snapshot(state, event, config)
    if isinstance(event, CancelOrDisconnect) and phase is not FsmPhase.CLOSED:
        return _stop(state, FsmPhase.CLOSED, event.reason)
    if phase in _TERMINAL:
        return state, ()
    if isinstance(event, (MarkContentObserved, FinishFinalDrain)):
        return _stop(state, FsmPhase.DRAINED, "terminal_barrier")
    if isinstance(event, DisableMidTurn):
        return _stop(state, FsmPhase.DISABLED, "disabled")
    if phase is FsmPhase.IDLE:
        if isinstance(event, InitializeTurn):
            return _initialize(state, event)
        return state, ()
    return _advance(state, event), ()
