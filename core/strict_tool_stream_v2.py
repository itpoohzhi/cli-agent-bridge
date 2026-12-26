"""Потоковая проверка кадра вызовов инструментов версии 2."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum

from core.tool_channel_fsm import decode_utf8_chunk
from core.tool_contract_v2 import (
    CLOSE_TAG,
    OPEN_TAG,
    ToolContractCode,
    ToolContractResult,
    ToolContractV2Config,
    accept_result,
    parse_tool_block_v2,
    reject_result,
)
from core.transport_failure_contracts import ParsedToolCall

_STRING_STOP = re.compile(r'["\\]')
_OUTSIDE_STOP = re.compile(r'["<]')
_TAG_LENGTH = max(len(OPEN_TAG), len(CLOSE_TAG))


class ToolStreamPhase(StrEnum):
    OUTSIDE = "outside"
    IN_BLOCK = "in_block"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ToolStreamState:
    phase: ToolStreamPhase = ToolStreamPhase.OUTSIDE
    session_epoch: int = 1
    config: ToolContractV2Config = field(default_factory=ToolContractV2Config)
    total_bytes: int = 0
    pending_utf8: bytes = b""
    outside_buf: str = ""
    block_buf: str = ""
    scan_pos: int = 0
    in_string: bool = False
    escaped: bool = False
    keys_used: int = 0
    staged_calls: tuple[ParsedToolCall, ...] = ()
    result: ToolContractResult | None = None


@dataclass(frozen=True, slots=True)
class BytesReceived:
    data: bytes
    epoch: int = 1


@dataclass(frozen=True, slots=True)
class EndOfStream:
    epoch: int = 1


@dataclass(frozen=True, slots=True)
class Cancel:
    epoch: int = 1


@dataclass(frozen=True, slots=True)
class EmitToolCallEffect:
    call: ParsedToolCall


@dataclass(frozen=True, slots=True)
class StreamCompletedEffect:
    result: ToolContractResult


ToolStreamEvent = BytesReceived | EndOfStream | Cancel
ToolStreamEffect = EmitToolCallEffect | StreamCompletedEffect


def _stop(
    state: ToolStreamState, phase: ToolStreamPhase, result: ToolContractResult | None = None,
) -> ToolStreamState:
    return ToolStreamState(
        phase=phase, session_epoch=state.session_epoch, config=state.config,
        total_bytes=state.total_bytes, result=result,
    )


def _reject(state: ToolStreamState, code: ToolContractCode, detail: str) -> ToolStreamState:
    result = reject_result(code, detail, byte_length=state.total_bytes)
    return _stop(state, ToolStreamPhase.REJECTED, result)


def _envelope_error(state: ToolStreamState, detail: str) -> ToolStreamState:
    return _reject(state, ToolContractCode.UNCLOSED_OR_WRONG_ENVELOPE, detail)


def _tag_prefix(text: str) -> bool:
    return OPEN_TAG.startswith(text) or CLOSE_TAG.startswith(text)


def _outside_error(state: ToolStreamState) -> ToolStreamState:
    if state.staged_calls:
        return _reject(state, ToolContractCode.TRAILING_AFTER_JSON, "trailing_after_json")
    return _envelope_error(state, "wrong_envelope_other")


def _advance_outside(state: ToolStreamState) -> ToolStreamState:
    buf = state.outside_buf.lstrip()
    if buf.startswith(OPEN_TAG):
        return replace(
            state, phase=ToolStreamPhase.IN_BLOCK, outside_buf="", block_buf=buf[len(OPEN_TAG):],
            scan_pos=0, in_string=False, escaped=False,
        )
    if buf.startswith(CLOSE_TAG):
        return _envelope_error(state, "unexpected_service_tag")
    if _tag_prefix(buf):
        return replace(state, outside_buf=buf)
    return _outside_error(state)


def _close_block(state: ToolStreamState, pos: int) -> ToolStreamState:
    budget = [state.keys_used]
    result = parse_tool_block_v2(state.block_buf[:pos], state.config, key_budget=budget)
    if not result.ok:
        return _stop(state, ToolStreamPhase.REJECTED, replace(result, byte_length=state.total_bytes))
    if len(state.staged_calls) + len(result.calls) > state.config.max_calls:
        return _reject(state, ToolContractCode.KEYS_LIMIT_EXCEEDED, "calls_limit_exceeded")
    return replace(
        state, phase=ToolStreamPhase.OUTSIDE, outside_buf=state.block_buf[pos + len(CLOSE_TAG):],
        block_buf="", scan_pos=0, in_string=False, escaped=False, keys_used=budget[0],
        staged_calls=state.staged_calls + result.calls,
    )


def _scan_tag(state: ToolStreamState, pos: int) -> ToolStreamState | None:
    buf = state.block_buf
    if buf.startswith(CLOSE_TAG, pos):
        return _close_block(state, pos)
    if buf.startswith(OPEN_TAG, pos):
        return _envelope_error(state, "unexpected_service_tag")
    if len(buf) - pos < _TAG_LENGTH and _tag_prefix(buf[pos:]):
        return replace(state, scan_pos=pos, in_string=False, escaped=False)
    return None


def _scan_block(state: ToolStreamState) -> ToolStreamState:
    buf = state.block_buf
    pos = state.scan_pos
    in_string = state.in_string
    if state.escaped:
        if pos == len(buf):
            return state
        pos += 1
    while pos < len(buf):
        match = (_STRING_STOP if in_string else _OUTSIDE_STOP).search(buf, pos)
        if match is None:
            pos = len(buf)
            break
        pos = match.start()
        if buf[pos] == '"':
            in_string = not in_string
        elif in_string:
            pos += 2
            if pos > len(buf):
                return replace(state, scan_pos=len(buf), in_string=True, escaped=True)
            continue
        else:
            transition = _scan_tag(state, pos)
            if transition is not None:
                return transition
        pos += 1
    return replace(state, scan_pos=pos, in_string=in_string, escaped=False)


def _drain(state: ToolStreamState) -> ToolStreamState:
    while True:
        if state.phase is ToolStreamPhase.OUTSIDE:
            state = _advance_outside(state)
            if state.phase is not ToolStreamPhase.IN_BLOCK:
                return state
        state = _scan_block(state)
        if state.phase is not ToolStreamPhase.OUTSIDE:
            return state


def _receive(state: ToolStreamState, data: bytes) -> ToolStreamState:
    state = replace(state, total_bytes=state.total_bytes + len(data))
    if state.total_bytes > state.config.max_frame_bytes:
        return _reject(state, ToolContractCode.TOOL_PAYLOAD_TOO_LARGE, "payload_too_large")
    text, pending, diag = decode_utf8_chunk(state.pending_utf8, data, final=False)
    if diag is not None:
        return _reject(state, ToolContractCode.INVALID_UTF8, "invalid_utf8")
    state = replace(state, pending_utf8=pending)
    if not text:
        return state
    if state.phase is ToolStreamPhase.OUTSIDE:
        return _drain(replace(state, outside_buf=state.outside_buf + text))
    return _drain(replace(state, block_buf=state.block_buf + text))


def _finish(state: ToolStreamState) -> ToolStreamState:
    if state.pending_utf8:
        _, _, diag = decode_utf8_chunk(state.pending_utf8, b"", final=True)
        if diag is not None:
            return _reject(state, ToolContractCode.INVALID_UTF8, "invalid_utf8")
    if state.phase is ToolStreamPhase.IN_BLOCK:
        return _envelope_error(state, "unclosed")
    rem = state.outside_buf.lstrip()
    if rem:
        if rem.startswith(CLOSE_TAG):
            return _envelope_error(state, "unexpected_service_tag")
        if _tag_prefix(rem) or rem.startswith(OPEN_TAG[:-1]):
            return _envelope_error(state, "unclosed")
        return _outside_error(state)
    if not state.staged_calls:
        return _envelope_error(state, "unclosed")
    result = accept_result(state.staged_calls, byte_length=state.total_bytes)
    return replace(state, phase=ToolStreamPhase.ACCEPTED, result=result)


def step(
    state: ToolStreamState, event: ToolStreamEvent,
) -> tuple[ToolStreamState, tuple[ToolStreamEffect, ...]]:
    if event.epoch != state.session_epoch or state.phase in (
        ToolStreamPhase.ACCEPTED, ToolStreamPhase.REJECTED, ToolStreamPhase.CANCELLED,
    ):
        return state, ()
    if isinstance(event, Cancel):
        return _stop(state, ToolStreamPhase.CANCELLED), ()
    state = _receive(state, event.data) if isinstance(event, BytesReceived) else _finish(state)
    result = state.result
    if result is None:
        return state, ()
    if state.phase is ToolStreamPhase.ACCEPTED:
        calls = tuple(EmitToolCallEffect(call) for call in state.staged_calls)
        return state, (*calls, StreamCompletedEffect(result))
    return state, (StreamCompletedEffect(result),)


class ToolStreamV2:
    def __init__(
        self, config: ToolContractV2Config | None = None, *, session_epoch: int = 1,
    ) -> None:
        self._state = ToolStreamState(
            session_epoch=session_epoch, config=config if config is not None else ToolContractV2Config(),
        )

    def _epoch(self, epoch: int | None) -> int:
        return self._state.session_epoch if epoch is None else epoch

    def feed(self, data: bytes, *, epoch: int | None = None) -> tuple[ToolStreamEffect, ...]:
        self._state, effects = step(self._state, BytesReceived(data, self._epoch(epoch)))
        return effects

    def finish(self, *, epoch: int | None = None) -> tuple[ToolStreamEffect, ...]:
        self._state, effects = step(self._state, EndOfStream(self._epoch(epoch)))
        return effects

    def cancel(self, *, epoch: int | None = None) -> None:
        self._state, _ = step(self._state, Cancel(self._epoch(epoch)))

    @property
    def phase(self) -> ToolStreamPhase:
        return self._state.phase

    @property
    def result(self) -> ToolContractResult | None:
        return self._state.result

    @property
    def total_bytes(self) -> int:
        return self._state.total_bytes

    @property
    def state(self) -> ToolStreamState:
        return self._state
