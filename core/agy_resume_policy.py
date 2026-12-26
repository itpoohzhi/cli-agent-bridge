"""Политика resume разговоров AGY и разрешение доменных исходов v2."""

from __future__ import annotations

from dataclasses import dataclass

from core.agy_flag_config import read_agy_flag_bool
from core.terminal_outcome_v2 import (
    ResumeV2ConflictError, SubmissionUnknownError, TerminalOutcomeCode,
    classify_resume_decision_v2, resolve_outcome,
)

AGY_RESUME_FLAG = "BRIDGE_AGY_CONVERSATION_RESUME_ENABLED"
AGY_RESUME_V2_FLAG = "BRIDGE_AGY_RESUME_V2_ENABLED"
AGY_OP_LEDGER_V2_FLAG = "BRIDGE_AGY_OP_LEDGER_V2_ENABLED"


def agy_resume_enabled() -> bool:
    """Читает флаг resume через единый резолвер AGY без кэша (default False)."""
    return read_agy_flag_bool(AGY_RESUME_FLAG, default=False)


def agy_resume_v2_enabled() -> bool:
    """Читает флаг resume v2 через единый резолвер AGY."""
    return read_agy_flag_bool(AGY_RESUME_V2_FLAG, default=False)


def agy_op_ledger_v2_enabled() -> bool:
    """Читает флаг журнала операций v2 через единый резолвер AGY."""
    return read_agy_flag_bool(AGY_OP_LEDGER_V2_FLAG, default=False)


@dataclass(frozen=True, slots=True)
class V2LeaseContext:
    key: tuple[str, str]
    version: int
    lease_token: str
    operation_id: str


def resolve_v2_prepare_conflict(reason: str, *, has_acked: bool, operation_id: str = "") -> None:
    code = classify_resume_decision_v2(reason, has_acked_checkpoint=has_acked)
    if code is TerminalOutcomeCode.PROMPT_REWRITTEN or code is TerminalOutcomeCode.RESUME_CONFLICT:
        raise ResumeV2ConflictError(resolve_outcome(code, operation_id=operation_id, detail=reason))


def resolve_v2_lease_failure(operation_id: str = "", detail: str = "claim_lost") -> ResumeV2ConflictError:
    return ResumeV2ConflictError(resolve_outcome(
        TerminalOutcomeCode.RESUME_CONFLICT, operation_id=operation_id, detail=detail,
    ))


def resolve_v2_stream_abort(operation_id: str = "", detail: str = "submission_unknown") -> SubmissionUnknownError:
    return SubmissionUnknownError(resolve_outcome(
        TerminalOutcomeCode.SUBMISSION_UNKNOWN, operation_id=operation_id, detail=detail,
    ))


def map_v2_settle_outcome(reason: str) -> TerminalOutcomeCode:
    if reason in ("", "committed"):
        return TerminalOutcomeCode.COMPLETED
    if reason in ("resume_conflict", "epoch_stale", "claim_lost"):
        return TerminalOutcomeCode.RESUME_CONFLICT
    if reason in ("tool_parse_error", "TOOL_PARSE_ERROR"):
        return TerminalOutcomeCode.TOOL_PARSE_ERROR
    if reason == "live_invalidated":
        return TerminalOutcomeCode.LIVE_INVALIDATED
    if reason == "submission_unknown":
        return TerminalOutcomeCode.SUBMISSION_UNKNOWN
    return TerminalOutcomeCode.TURN_FAILED


def evaluate_v2_prepare(reason: str, *, has_acked: bool, operation_id: str = "") -> None:
    resolve_v2_prepare_conflict(reason, has_acked=has_acked, operation_id=operation_id)


def settle_v2_outcome(reason: str) -> TerminalOutcomeCode:
    return map_v2_settle_outcome(reason)
