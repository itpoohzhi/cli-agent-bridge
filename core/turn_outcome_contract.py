"""Turn outcomes and transport-independent emission tracking."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

__all__ = [
    "TurnOutcomeKind",
    "LaneState",
    "IsolationMode",
    "DEFAULT_REDACTED_TAIL_MAX_BYTES",
    "MAX_REDACTED_TAIL_BYTES",
    "MIN_REDACTED_TAIL_BYTES",
    "EmissionSnapshot",
    "EmissionLedger",
    "TurnOutcome",
    "clamp_tail_max_bytes",
    "build_redacted_tail",
    "format_turn_done_fields",
    "classify_parser_error_kind",
    "format_dispatch_done_suffix",
]

TurnOutcomeKind = Literal[
    "ok",
    "truncated",
    "malformed",
    "client_disconnected",
    "native_slip",
    "empty",
    "thinking_only",
    "infra_error",
]
LaneState = Literal["cold", "fallback", "resident", "standby", "zero_canon", "unknown"]
IsolationMode = Literal["off", "audit", "enforce"]

DEFAULT_REDACTED_TAIL_MAX_BYTES: Final[int] = 512
MAX_REDACTED_TAIL_BYTES: Final[int] = 512
MIN_REDACTED_TAIL_BYTES: Final[int] = 64
_MAX_CALL_IDS: Final[int] = 64
_TAIL_CHARS: Final[int] = 32
_OPEN_TAG: Final[str] = chr(60) + "tool_call>"
_CLOSE_TAG: Final[str] = chr(60) + "/tool_call>"
_TAGS = re.compile(f"{re.escape(_OPEN_TAG)}|{re.escape(_CLOSE_TAG)}")
_QUOTES: Final[str] = "\"'"


@dataclass(frozen=True, slots=True)
class EmissionSnapshot:
    possibly_emitted: bool
    emitted_call_count: int
    call_ids: tuple[str, ...]


class EmissionLedger:
    """Record attempted transport emissions for one turn."""

    __slots__ = ("_possibly_emitted", "_emitted_call_count", "_call_ids")

    def __init__(self) -> None:
        self._possibly_emitted: bool = False
        self._emitted_call_count: int = 0
        self._call_ids: list[str] = []

    @property
    def possibly_emitted(self) -> bool:
        return self._possibly_emitted

    @property
    def emitted_call_count(self) -> int:
        return self._emitted_call_count

    def mark_before_emit(self, call_id: str | None = None) -> None:
        """Call before writing to the transport, even if the write may fail."""
        self._possibly_emitted = True
        self._emitted_call_count += 1
        if isinstance(call_id, str) and call_id and len(self._call_ids) < _MAX_CALL_IDS:
            self._call_ids.append(call_id)

    def can_blind_retry(self) -> bool:
        return not self._possibly_emitted

    def snapshot(self) -> EmissionSnapshot:
        return EmissionSnapshot(
            self._possibly_emitted, self._emitted_call_count, tuple(self._call_ids)
        )


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    kind: TurnOutcomeKind
    request_id: str = ""
    error_kind: str = ""
    lane_state: LaneState = "unknown"
    effective_json_repair_enabled: bool = False
    isolation_mode: IsolationMode = "off"
    reason_code: str = ""
    secondary_reasons: tuple[str, ...] = ()
    emitted_before_error: bool = False
    redacted_tail: str = ""


def clamp_tail_max_bytes(value: int) -> int:
    return min(MAX_REDACTED_TAIL_BYTES, max(MIN_REDACTED_TAIL_BYTES, value))


def _tail_class(char: str) -> str:
    if char.isalpha():
        return "A"
    if char.isdigit():
        return "D"
    if char.isspace():
        return "W"
    if char in "{}[]":
        return "B"
    if char in _QUOTES:
        return "Q"
    if char in "<>":
        return "T"
    if char in ":,":
        return "C"
    return "P"


def _tag_counts(raw_text: str) -> tuple[int, int, bool]:
    opens = closes = pending = 0
    for token in _TAGS.finditer(raw_text):
        if token[0] == _OPEN_TAG:
            opens += 1
            pending += 1
        else:
            closes += 1
            pending = max(0, pending - 1)
    return opens, closes, pending > 0


@dataclass(frozen=True, slots=True)
class _TailStructure:
    open_tags: int
    close_tags: int
    brace_open: int
    brace_close: int
    quote_count: int
    newline_count: int
    char_len: int
    byte_len: int
    has_trailing_brace: bool
    has_unclosed_tag: bool
    tail_classes: str


def _summarize_tail(raw_text: str) -> _TailStructure:
    opens, closes, unclosed = _tag_counts(raw_text)
    return _TailStructure(
        open_tags=opens,
        close_tags=closes,
        brace_open=raw_text.count("{"),
        brace_close=raw_text.count("}"),
        quote_count=sum(raw_text.count(quote) for quote in _QUOTES),
        newline_count=raw_text.count("\n"),
        char_len=len(raw_text),
        byte_len=len(raw_text.encode("utf-8", errors="replace")),
        has_trailing_brace=raw_text.rstrip().endswith("}"),
        has_unclosed_tag=unclosed,
        tail_classes="".join(_tail_class(char) for char in raw_text[-_TAIL_CHARS:]),
    )


def build_redacted_tail(
    raw_text: str, *, max_bytes: int = DEFAULT_REDACTED_TAIL_MAX_BYTES
) -> str:
    """Render only allowlisted counts and fixed ASCII character classes."""
    tail = _summarize_tail(raw_text)
    summary = (
        f"len={tail.char_len} bytes={tail.byte_len} open={tail.open_tags} "
        f"close={tail.close_tags} braces={tail.brace_open}/{tail.brace_close} "
        f"quotes={tail.quote_count} nl={tail.newline_count} "
        f"unclosed={int(tail.has_unclosed_tag)} tail={tail.tail_classes}"
    )
    return summary[:clamp_tail_max_bytes(max_bytes)]


def format_turn_done_fields(outcome: TurnOutcome) -> dict[str, object]:
    return {
        "request_id": outcome.request_id,
        "outcome_kind": outcome.kind,
        "error_kind": outcome.error_kind,
        "lane_state": outcome.lane_state,
        "effective_json_repair_enabled": outcome.effective_json_repair_enabled,
        "isolation_mode": outcome.isolation_mode,
        "reason_code": outcome.reason_code,
        "secondary_reasons": list(outcome.secondary_reasons),
        "emitted_before_error": outcome.emitted_before_error,
        "redacted_tail": outcome.redacted_tail,
    }


def classify_parser_error_kind(message: str) -> TurnOutcomeKind:
    normalized = message.casefold()
    if any(marker in normalized for marker in ("unclosed", "truncat", "eof", "unexpected end")):
        return "truncated"
    if "disconnect" in normalized:
        return "client_disconnected"
    if any(marker in normalized for marker in ("malformed", "json", "parse")):
        return "malformed"
    return "infra_error"


_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]")


def format_dispatch_done_suffix(
    out: Mapping[str, object], *, request_id: str = "", observe_enabled: bool = False
) -> str:
    if not observe_enabled:
        return ""
    raw_err = str(out.get("err") or "")
    raw_ek = str(out.get("error_kind") or "")
    ek = _SAFE_TOKEN_RE.sub("", raw_ek or (classify_parser_error_kind(raw_err) if raw_err else ""))
    rid = _SAFE_TOKEN_RE.sub("", request_id)
    outcome = TurnOutcome(
        kind="ok" if str(out.get("state") or "") in ("ok", "completed", "done") and out.get("rc") == 0 else classify_parser_error_kind(raw_ek or raw_err),
        request_id=rid,
        error_kind=ek,
        lane_state="unknown",
    )
    fields = format_turn_done_fields(outcome)
    return "".join(f" {k}={v}" for k, v in fields.items())
