"""Vendor independent terminal SSE error contract (opt in)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Protocol, cast
from dataclasses import dataclass, field
from enum import StrEnum
from time import time

from core.runtime_env import flag_enabled
from core import stream_framing


class _LegacyFraming(Protocol):
    build_stream_error_chunk: Callable[..., dict[str, object]]
    format_sse_event: Callable[[dict[str, object]], str]


def _legacy_framing(module: object) -> _LegacyFraming:
    """Narrow the existing serializer's unparameterized dict API at one boundary."""
    return cast(_LegacyFraming, module)


class TerminalReasonCode(StrEnum):
    SSE_LIMIT_EXCEEDED = "SSE_LIMIT_EXCEEDED"
    UPSTREAM_EOF = "UPSTREAM_EOF"
    CLIENT_DISCONNECTED = "CLIENT_DISCONNECTED"
    TOOL_PARSE_ERROR = "TOOL_PARSE_ERROR"
    MISSING_FINISH_REASON = "MISSING_FINISH_REASON"
    RETRY_BUDGET_EXHAUSTED = "RETRY_BUDGET_EXHAUSTED"
    UPSTREAM_PERMANENT = "UPSTREAM_PERMANENT"
    OPERATION_ALREADY_COMMITTED = "OPERATION_ALREADY_COMMITTED"
    OPERATION_IN_FLIGHT = "OPERATION_IN_FLIGHT"
    RETRY_LEDGER_UNAVAILABLE = "RETRY_LEDGER_UNAVAILABLE"


class EmissionState(StrEnum):
    NONE = "none"
    REASONING = "reasoning"
    TOOL_CALL = "tool_call"
    CONTENT = "content"


class CommitState(StrEnum):
    UNCOMMITTED = "uncommitted"
    PUBLISH_INTENT = "publish_intent"
    PUBLISHED = "published"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalErrorRecord:
    reason_code: TerminalReasonCode
    terminal: bool = True
    retryable: bool = False
    emission_state: EmissionState = EmissionState.NONE
    commit_state: CommitState = CommitState.UNCOMMITTED
    req_id: str = ""
    operation_id: str = ""
    attempt: int = 1
    bytes_emitted: int = 0
    wall_ts: float = field(default_factory=time)
    # Diagnostics are deliberately excluded from wire/log output: never echo upstream secrets.
    detail: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if self.detail:
            object.__setattr__(
                self, "detail", stream_framing.sanitize_error_message(self.detail)
            )


def terminal_contract_enabled() -> bool:
    """The existing runtime resolver defaults to False and fails closed."""
    return flag_enabled("BRIDGE_TERMINAL_CONTRACT")


def format_terminal_log_fields(record: TerminalErrorRecord) -> dict[str, object]:
    return {
        "reason_code": record.reason_code.value,
        "wall_ts": record.wall_ts,
        "req_id": record.req_id,
        "bytes_emitted": record.bytes_emitted,
        "emission_state": record.emission_state.value,
        "commit_state": record.commit_state.value,
        "operation_id": record.operation_id,
        "attempt": record.attempt,
    }


def format_terminal_error_sse(record: TerminalErrorRecord) -> str:
    error = dict(
        format_terminal_log_fields(record),
        terminal=record.terminal,
        retryable=record.retryable,
    )
    return (
        "event: error\ndata: "
        + json.dumps({"error": error}, ensure_ascii=False)
        + "\n\ndata: [DONE]\n\n"
    )


def terminal_reason_for_error(code: str) -> TerminalReasonCode:
    """Map protocol failure categories without inspecting vendor names or diagnostics."""
    if code in ("OPERATION_ALREADY_COMMITTED", "OPERATION_IN_FLIGHT", "RETRY_LEDGER_UNAVAILABLE"):
        return TerminalReasonCode(code)
    if code in ("SSE_LIMIT_EXCEEDED", "upstream_response_too_large"):
        return TerminalReasonCode.SSE_LIMIT_EXCEEDED
    if code in ("tool_call_parse_error", "upstream_tool_mode_violation"):
        return TerminalReasonCode.TOOL_PARSE_ERROR
    if code == "upstream_incomplete_stream":
        return TerminalReasonCode.MISSING_FINISH_REASON
    if code == "upstream_stream_error":
        return TerminalReasonCode.UPSTREAM_EOF
    return TerminalReasonCode.UPSTREAM_PERMANENT


def _emission_state(value: object) -> EmissionState:
    try:
        return EmissionState(str(value))
    except ValueError:
        return EmissionState.NONE


def _commit_state(value: object) -> CommitState:
    try:
        return CommitState(str(value))
    except ValueError:
        return CommitState.UNKNOWN


def terminal_record_from_context(
    context: Mapping[str, object], code: str
) -> TerminalErrorRecord:
    return TerminalErrorRecord(
        reason_code=terminal_reason_for_error(code),
        req_id=str(context.get("id") or ""),
        emission_state=_emission_state(context.get("emission_state")),
        commit_state=_commit_state(context.get("commit_state")),
        bytes_emitted=int(str(context.get("bytes_emitted") or 0)),
    )


def format_compatible_error_sse(
    context: Mapping[str, object],
    code: str,
    message: str,
    usage: Mapping[str, object] | None,
    record: TerminalErrorRecord | None,
) -> str:
    """Keep the legacy envelope unchanged when the terminal contract is disabled."""
    if record is not None:
        return format_terminal_error_sse(record)
    reason = (
        "stop"
        if stream_framing.is_graceful_error_framing_enabled()
        and code not in ("upstream_tool_mode_violation", "upstream_response_filter")
        else None
    )
    framing = _legacy_framing(stream_framing)
    completion_id = (
        cast(str | None, context.get("id"))
        if "choice_indices" in context
        else str(context.get("id") or "chatcmpl-passthrough")
    )
    payload = framing.build_stream_error_chunk(
        message=message,
        model=str(context.get("model") or ""),
        code=code,
        finish_reason=reason,
        completion_id=completion_id,
        created=cast(int | None, context.get("created")),
        usage=usage,
        choice_indices=cast(list[int] | None, context.get("choice_indices")),
    )
    return framing.format_sse_event(payload) + "data: [DONE]\n\n"


def emission_state_from_delta(delta: Mapping[str, object], previous: str) -> str:
    for channel, state in (
        ("tool_calls", "tool_call"),
        ("content", "content"),
        ("reasoning_content", "reasoning"),
    ):
        if delta.get(channel):
            return state
    return previous
