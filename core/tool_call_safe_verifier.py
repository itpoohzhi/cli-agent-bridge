"""Bounded, linear-time verifier for emulated tool-call envelopes.

The scanner walks the payload strictly left to right without regular
expressions. It fails closed: any refused block refuses the whole payload.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal, NoReturn, cast

from core.turn_outcome_contract import (
    EmissionLedger,
    TurnOutcomeKind,
    build_redacted_tail,
)

DEFAULT_MAX_CHARS: Final[int] = 262_144
DEFAULT_MAX_BYTES: Final[int] = 393_216

# Built dynamically so the literal markers never appear in this source file.
OPEN_TAG: Final[str] = chr(60) + "tool_call>"
CLOSE_TAG: Final[str] = chr(60) + "/tool_call>"

_JSON_WHITESPACE: Final[str] = " \t\r\n"

VerifyStatus = Literal[
    "ok", "incomplete", "truncated", "malformed", "ambiguous", "oversize"
]
_ScanKind = Literal["closed", "unbalanced", "tag_in_string"]

_OUTCOME_KINDS: Final[dict[VerifyStatus, TurnOutcomeKind]] = {
    "ok": "ok", "incomplete": "truncated", "truncated": "truncated",
    "malformed": "malformed", "ambiguous": "malformed", "oversize": "malformed"
}
_ERROR_KINDS: Final[dict[VerifyStatus, str]] = {
    "ok": "", "incomplete": "unclosed_tool_call",
    "truncated": "unclosed_tool_call", "malformed": "malformed_tool_call_json",
    "ambiguous": "ambiguous_close_tag", "oversize": "payload_oversize"
}


@dataclass(frozen=True, slots=True)
class VerifiedToolCall:
    """One tool call whose envelope and JSON body were fully verified."""

    name: str
    arguments: dict[str, object]
    raw_len: int
    repaired: bool = False


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """Outcome of verifying a complete payload."""

    status: VerifyStatus
    outcome_kind: TurnOutcomeKind
    calls: tuple[VerifiedToolCall, ...] = ()
    error_kind: str = ""
    redacted_tail: str = ""
    can_blind_retry: bool = True


@dataclass(frozen=True, slots=True)
class _Block:
    """Result of one envelope; ``call`` is set only when status is ok."""

    status: VerifyStatus
    end: int = -1
    call: VerifiedToolCall | None = None


def _utf8_len(text: str) -> int:
    """Return the UTF-8 size, tolerating lone surrogates."""
    return len(text.encode("utf-8", errors="surrogatepass"))


def _skip_whitespace(payload: str, pos: int) -> int:
    size = len(payload)
    while pos < size and payload[pos] in _JSON_WHITESPACE:
        pos += 1
    return pos


def _skip_string(payload: str, pos: int) -> int:
    """Return index after closing quote, or length; ``pos`` is past opener."""
    size = len(payload)
    while pos < size:
        char = payload[pos]
        if char == "\\":
            pos += 2
            continue
        pos += 1
        if char == '"':
            return pos
    return size


def _scan_object(payload: str, start: int) -> tuple[_ScanKind, int]:
    """Scan the object at ``start``; return kind and end, tag or stop index."""
    size = len(payload)
    depth = 0
    pos = start
    while pos < size:
        char = payload[pos]
        if char == '"':
            end = _skip_string(payload, pos + 1)
            tag = payload.find(CLOSE_TAG, pos, end)
            if tag >= 0:
                return "tag_in_string", tag
            pos = end
            continue
        if char == "<" and payload.startswith(CLOSE_TAG, pos):
            return "unbalanced", pos
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return "closed", pos + 1
        pos += 1
    return "unbalanced", size


def _reject_constant(token: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant: {token}")


def _load_object(raw: str) -> dict[str, object] | None:
    """Decode ``raw`` strictly, returning None unless it is an object."""
    try:
        data: object = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    return cast("dict[str, object]", data)


def _parse_call(raw: str) -> VerifiedToolCall | None:
    """Validate the required fields of a balanced tool-call object."""
    data = _load_object(raw)
    if data is None:
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    arguments = data.get("arguments")
    if isinstance(arguments, str):
        arguments = _load_object(arguments)
    if not isinstance(arguments, dict):
        return None
    typed_args = cast("dict[str, object]", arguments)
    return VerifiedToolCall(name=name, arguments=typed_args, raw_len=len(raw))


def _classify_missing_close(payload: str, pos: int) -> VerifyStatus:
    """Classify a block whose close tag is not where it should be."""
    closed = payload.find(CLOSE_TAG, pos)
    if closed < 0 or payload.find(OPEN_TAG, pos, closed) >= 0:
        return "truncated"
    return "malformed"


def _verify_block(payload: str, start: int) -> _Block:
    """Verify one envelope whose body starts at ``start``."""
    begin = _skip_whitespace(payload, start)
    if not payload.startswith("{", begin):
        return _Block(_classify_missing_close(payload, begin))
    kind, end = _scan_object(payload, begin)
    if kind == "tag_in_string":
        trailing = payload[end + len(CLOSE_TAG) :].strip()
        return _Block("ambiguous" if trailing else "truncated")
    if kind == "unbalanced":
        return _Block("truncated")
    close = _skip_whitespace(payload, end)
    if not payload.startswith(CLOSE_TAG, close):
        return _Block(_classify_missing_close(payload, close))
    call = _parse_call(payload[begin:end])
    if call is None:
        return _Block("malformed")
    return _Block("ok", close + len(CLOSE_TAG), call)


def _scan_blocks(
    payload: str,
) -> tuple[VerifyStatus, tuple[VerifiedToolCall, ...]]:
    """Verify every envelope, stopping at the first refused one."""
    calls: list[VerifiedToolCall] = []
    pos = 0
    while True:
        opened = payload.find(OPEN_TAG, pos)
        gap_end = opened if opened >= 0 else len(payload)
        if payload.find(CLOSE_TAG, pos, gap_end) >= 0:
            return "ambiguous", ()
        if opened < 0:
            return "ok", tuple(calls)
        block = _verify_block(payload, opened + len(OPEN_TAG))
        if block.call is None:
            return block.status, ()
        calls.append(block.call)
        pos = block.end


def verify_tool_call_payload(
    payload: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allow_tail_capture: bool = False,
    ledger: EmissionLedger | None = None,
) -> VerifyResult:
    """Verify all tool-call envelopes in ``payload`` in linear time."""
    status: VerifyStatus = "oversize"
    calls: tuple[VerifiedToolCall, ...] = ()
    if len(payload) <= max_chars and _utf8_len(payload) <= max_bytes:
        status, calls = _scan_blocks(payload)
    capture = allow_tail_capture and status != "ok"
    return VerifyResult(
        status=status, outcome_kind=_OUTCOME_KINDS[status], calls=calls,
        error_kind=_ERROR_KINDS[status],
        redacted_tail=build_redacted_tail(payload) if capture else "",
        can_blind_retry=True if ledger is None else ledger.can_blind_retry(),
    )


class StreamingToolCallVerifier:
    """Chunk feeder whose total work is linear in the streamed size."""

    def __init__(
        self,
        *,
        max_chars: int = DEFAULT_MAX_CHARS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        ledger: EmissionLedger | None = None,
    ) -> None:
        self._max_chars: int = max_chars
        self._max_bytes: int = max_bytes
        self._ledger: EmissionLedger = (
            ledger if ledger is not None else EmissionLedger()
        )
        self._chunks: list[str] = []
        self._char_count: int = 0
        self._byte_count: int = 0
        self._oversize: bool = False

    @property
    def ledger(self) -> EmissionLedger:
        """Ledger recording whether anything may have reached the client."""
        return self._ledger

    def feed(self, chunk: str) -> None:
        """Buffer ``chunk``; keep the limit-crossing chunk, drop later ones."""
        if self._oversize or not chunk:
            return
        self._chunks.append(chunk)
        self._char_count += len(chunk)
        self._byte_count += _utf8_len(chunk)
        over_chars = self._char_count > self._max_chars
        self._oversize = over_chars or self._byte_count > self._max_bytes

    def finalize(self, *, allow_tail_capture: bool = False) -> VerifyResult:
        """Join the buffered chunks once and verify the whole payload."""
        payload = "".join(self._chunks)
        self._chunks = [payload]
        return verify_tool_call_payload(
            payload,
            max_chars=self._max_chars,
            max_bytes=self._max_bytes,
            allow_tail_capture=allow_tail_capture,
            ledger=self._ledger,
        )

    def emit_verified(
        self, call: VerifiedToolCall,
        emit_fn: Callable[[VerifiedToolCall], object],
    ) -> bool:
        """Mark ledger, then emit; False only if ``emit_fn`` returns False."""
        self._ledger.mark_before_emit(call.name)
        return emit_fn(call) is not False
