"""Immutable, incremental framing for the strict tool-call v2 contract."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum

from core import tool_contract_v2 as v2
from core.tool_contract_v2 import ToolContractCode as Code
from core.tool_contract_v2 import ToolContractDetail as Detail
from core.transport_failure_contracts import ParsedToolCall

_IN_STRING = re.compile(r'["\\]')
_OUT_STRING = re.compile(r'["<]')
_TAG_LENGTH = max(len(v2.OPEN_TAG), len(v2.CLOSE_TAG))


class ToolStreamPhase(StrEnum):
    OUTSIDE = "outside"
    IN_BLOCK = "in_block"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class _ChunkNode:
    text: str
    prev: _ChunkNode | None = None


@dataclass(frozen=True, slots=True)
class ToolStreamState:
    phase: ToolStreamPhase = ToolStreamPhase.OUTSIDE
    session_epoch: int = 1
    config: v2.ToolContractV2Config = field(default_factory=v2.ToolContractV2Config.from_env)
    total_bytes: int = 0
    pending_utf8: bytes = b""
    outside_buf: str = ""
    staged_calls: tuple[ParsedToolCall, ...] = ()
    result: v2.ToolContractResult | None = None
    keys_used: int = 0
    in_string: bool = False
    escaped: bool = False
    block_chunks: _ChunkNode | None = field(default=None, repr=False)
    block_bytes: int = 0
    block_start_byte: int = 0
    pending_tag: str = ""
    outside_start_byte: int = 0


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
    result: v2.ToolContractResult


ToolStreamEvent = BytesReceived | EndOfStream | Cancel
ToolStreamEffect = EmitToolCallEffect | StreamCompletedEffect
_Effects = tuple[ToolStreamEffect, ...]


def _stop(state: ToolStreamState, result: v2.ToolContractResult | None = None) -> ToolStreamState:
    phase = ToolStreamPhase.CANCELLED
    if result is not None:
        phase = ToolStreamPhase.ACCEPTED if result.ok else ToolStreamPhase.REJECTED
    return ToolStreamState(
        phase=phase, session_epoch=state.session_epoch, config=state.config, total_bytes=state.total_bytes,
        keys_used=state.keys_used, result=result, staged_calls=result.calls if result is not None and result.ok else (),
    )


def _reject(state: ToolStreamState, code: Code, detail: Detail, end: int) -> ToolStreamState:
    return _stop(state, v2.ToolContractResult(v2.ContractVerdict.REJECT, code, detail, end))


def _outside(state: ToolStreamState, text: str, pos: int) -> tuple[ToolStreamState, int]:
    match = v2.NON_JSON_WS.search(text, pos)
    start = match.start() if match else len(text)
    offset = state.outside_start_byte + start - pos
    if not text.startswith(v2.OPEN_TAG, start):
        rem = text[start:]
        err = v2.classify_outside_prefix(rem, bool(state.staged_calls), eof=False) if rem else None
        if err is not None:
            return _stop(state, replace(err, byte_length=offset + err.byte_length)), len(text)
        return replace(state, outside_buf=rem, outside_start_byte=offset), len(text)
    body_start = offset + len(v2.OPEN_TAG)
    if len(state.staged_calls) >= state.config.max_calls:
        return _reject(state, Code.KEYS_LIMIT_EXCEEDED, Detail.CALLS_LIMIT_EXCEEDED, body_start), len(text)
    return replace(
        state, phase=ToolStreamPhase.IN_BLOCK, outside_buf="", block_start_byte=body_start,
    ), start + len(v2.OPEN_TAG)


def _at_tag(text: str, pos: int) -> bool:
    if text.startswith((v2.OPEN_TAG, v2.CLOSE_TAG), pos):
        return True
    if len(text) - pos >= _TAG_LENGTH:
        return False
    tail = text[pos:]
    return v2.OPEN_TAG.startswith(tail) or v2.CLOSE_TAG.startswith(tail)


def _scan(text: str, pos: int, quoted: bool, escaped: bool) -> tuple[int, bool, bool]:
    pos += int(escaped)
    while match := (_IN_STRING if quoted else _OUT_STRING).search(text, pos):
        pos = match.start()
        if text[pos] == '"':
            quoted = not quoted
        elif text[pos] == "\\":
            if pos + 1 == len(text):
                return len(text), True, True
            pos += 2
            continue
        elif _at_tag(text, pos):
            return pos, False, False
        pos += 1
    return len(text), quoted, False


def _join_chunks(chunks: _ChunkNode | None) -> str:
    parts: list[str] = []
    while chunks is not None:
        parts.append(chunks.text)
        chunks = chunks.prev
    parts.reverse()
    return "".join(parts)


_PAGE_SIZE = 4096


def _push_chunk(chunks: _ChunkNode | None, part: str) -> _ChunkNode | None:
    if not part:
        return chunks
    if chunks is not None and len(chunks.text) < _PAGE_SIZE and len(chunks.text) + len(part) <= _PAGE_SIZE:
        return _ChunkNode(chunks.text + part, chunks.prev)
    return _ChunkNode(part, chunks)


def _close(state: ToolStreamState, chunks: _ChunkNode | None, size: int) -> ToolStreamState:
    result, used = v2._parse_verified_block(_join_chunks(chunks), size, state.config, state.keys_used)
    if not result.ok:
        return _stop(state, replace(result, byte_length=state.block_start_byte + result.byte_length))
    return replace(
        state, phase=ToolStreamPhase.OUTSIDE, staged_calls=state.staged_calls + result.calls, keys_used=used,
        outside_start_byte=state.block_start_byte + size + len(v2.CLOSE_TAG),
        block_chunks=None, block_bytes=0, pending_tag="", in_string=False, escaped=False,
    )


def _block(state: ToolStreamState, text: str, pos: int) -> tuple[ToolStreamState, int]:
    end, quoted, escaped = _scan(text, pos, state.in_string, state.escaped)
    part = text[pos:end]
    chunks = _push_chunk(state.block_chunks, part)
    if end == len(text):
        size = state.total_bytes - len(state.pending_utf8) - state.block_start_byte
    else:
        size = state.block_bytes + (len(part) if part.isascii() else len(part.encode("utf-8")))
    if text.startswith(v2.CLOSE_TAG, end):
        return _close(state, chunks, size), end + len(v2.CLOSE_TAG)
    if text.startswith(v2.OPEN_TAG, end):
        offset = state.block_start_byte + size + len(v2.OPEN_TAG)
        return _reject(state, Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.UNEXPECTED_SERVICE_TAG, offset), len(text)
    return replace(
        state, block_chunks=chunks, block_bytes=size, pending_tag=text[end:], in_string=quoted, escaped=escaped,
    ), len(text)


def _drain(state: ToolStreamState, text: str) -> ToolStreamState:
    text = state.outside_buf + state.pending_tag + text
    pos = 0
    while pos < len(text) and state.result is None:
        advance = _block if state.phase is ToolStreamPhase.IN_BLOCK else _outside
        state, pos = advance(state, text, pos)
    return state


def _receive(state: ToolStreamState, data: bytes) -> ToolStreamState:
    room = state.config.max_frame_bytes - state.total_bytes
    overflow_pending = len(data) > room
    base = state.total_bytes - len(state.pending_utf8)
    buf = state.pending_utf8 + (data[:room] if overflow_pending else data)
    pending = b""
    invalid: int | None = None
    try:
        text = buf.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        text = buf[:exc.start].decode("utf-8")
        if exc.end == len(buf) and exc.reason == "unexpected end of data":
            pending = buf[exc.start:]
        else:
            invalid = base + exc.end + int(exc.reason == "invalid continuation byte")
    consumed = base + len(buf) if invalid is None else base + len(text.encode("utf-8"))
    state = _drain(replace(state, total_bytes=consumed, pending_utf8=pending), text)
    if state.result is not None:
        return state
    if invalid is not None:
        return _reject(replace(state, total_bytes=invalid), Code.INVALID_UTF8, Detail.INVALID_UTF8, invalid)
    if overflow_pending:
        end = state.config.max_frame_bytes + 1
        return _reject(replace(state, total_bytes=end), Code.TOOL_PAYLOAD_TOO_LARGE, Detail.PAYLOAD_TOO_LARGE, end)
    return state


def _finish(state: ToolStreamState) -> ToolStreamState:
    if state.pending_utf8:
        return _reject(state, Code.INVALID_UTF8, Detail.INVALID_UTF8, state.total_bytes)
    if state.phase is ToolStreamPhase.IN_BLOCK:
        return _reject(state, Code.UNCLOSED_OR_WRONG_ENVELOPE, Detail.UNCLOSED, state.total_bytes)
    rem = state.outside_buf.lstrip(v2.JSON_WHITESPACE)
    err = v2.classify_outside_prefix(rem, bool(state.staged_calls), eof=True)
    if err is not None:
        start = state.outside_start_byte + len(state.outside_buf) - len(rem)
        return _stop(state, replace(err, byte_length=start + err.byte_length if rem else state.total_bytes))
    return _stop(state, v2.ToolContractResult(
        v2.ContractVerdict.ACCEPT, Code.OK, Detail.OK, state.total_bytes, state.staged_calls,
    ))


def step(state: ToolStreamState, event: ToolStreamEvent) -> tuple[ToolStreamState, _Effects]:
    if event.epoch != state.session_epoch or state.phase not in (ToolStreamPhase.OUTSIDE, ToolStreamPhase.IN_BLOCK):
        return state, ()
    if isinstance(event, Cancel):
        return _stop(state), ()
    updated = _finish(state) if isinstance(event, EndOfStream) else _receive(state, event.data)
    result = updated.result
    if result is None:
        return updated, ()
    effects = tuple(EmitToolCallEffect(call) for call in updated.staged_calls)
    return updated, (*effects, StreamCompletedEffect(result))


class ToolStreamV2:
    def __init__(self, config: v2.ToolContractV2Config | None = None, *, session_epoch: int = 1) -> None:
        self._state = ToolStreamState(
            session_epoch=session_epoch, config=v2.ToolContractV2Config.from_env() if config is None else config,
        )

    @property
    def state(self) -> ToolStreamState:
        return self._state

    @property
    def phase(self) -> ToolStreamPhase:
        return self._state.phase

    @property
    def result(self) -> v2.ToolContractResult | None:
        return self._state.result

    @property
    def total_bytes(self) -> int:
        return self._state.total_bytes

    def _send(self, event: ToolStreamEvent) -> _Effects:
        self._state, effects = step(self._state, event)
        return effects

    def feed(self, data: bytes, *, epoch: int | None = None) -> _Effects:
        return self._send(BytesReceived(data, self._state.session_epoch if epoch is None else epoch))

    def finish(self, *, epoch: int | None = None) -> _Effects:
        return self._send(EndOfStream(self._state.session_epoch if epoch is None else epoch))

    def cancel(self, *, epoch: int | None = None) -> _Effects:
        return self._send(Cancel(self._state.session_epoch if epoch is None else epoch))
