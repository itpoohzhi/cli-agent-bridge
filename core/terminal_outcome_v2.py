from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

__all__ = (
    "RESUME_SCHEMA_V1",
    "RESUME_SCHEMA_V2",
    "RESUME_RESET_HEADER",
    "RESUME_RESET_COLD",
    "PREFIX_REWRITE_OUTCOME",
    "OperationPhase",
    "FAILOVER_ALLOWED_PHASES",
    "POST_RESERVED_PHASES",
    "is_failover_allowed_phase",
    "TerminalOutcomeCode",
    "OutcomeSpec",
    "OUTCOME_TABLE",
    "TerminalOutcomeRecord",
    "resolve_outcome",
    "parse_turn_record",
    "classify_resume_decision_v2",
    "ResumeV2ConflictError",
    "SubmissionUnknownError",
    "LedgerBlockedError",
    "LedgerAlreadyCompletedError",
)

RESUME_SCHEMA_V1: Final[str] = "agy-turn/1"
RESUME_SCHEMA_V2: Final[str] = "agy-turn/2"
RESUME_RESET_HEADER: Final[str] = "X-Resume-Reset"
RESUME_RESET_COLD: Final[str] = "cold"
PREFIX_REWRITE_OUTCOME: Final[str] = "resume_conflict_reset_cold"


class OperationPhase(StrEnum):
    ADMITTED = "ADMITTED"
    QUEUED = "QUEUED"
    RESERVED = "RESERVED"
    DISPATCHED = "DISPATCHED"
    TERMINAL = "TERMINAL"
    SUBMISSION_UNKNOWN = "submission_unknown"


FAILOVER_ALLOWED_PHASES: Final[frozenset[OperationPhase]] = frozenset({
    OperationPhase.ADMITTED,
    OperationPhase.QUEUED,
})
POST_RESERVED_PHASES: Final[frozenset[OperationPhase]] = frozenset({
    OperationPhase.RESERVED,
    OperationPhase.DISPATCHED,
    OperationPhase.TERMINAL,
    OperationPhase.SUBMISSION_UNKNOWN,
})


def is_failover_allowed_phase(phase: OperationPhase | str | None) -> bool:
    """Разрешает переключение до резервирования и для записей без фазы."""
    return phase is None or phase in FAILOVER_ALLOWED_PHASES


class TerminalOutcomeCode(StrEnum):
    COMPLETED = "completed"
    QUEUE_OVERFLOW = "queue_overflow"
    QUEUE_TIMEOUT = "queue_timeout"
    SUBMISSION_UNKNOWN = "submission_unknown"
    RESUME_CONFLICT = "resume_conflict"
    PROMPT_REWRITTEN = "prompt_rewritten"
    TOOL_PARSE_ERROR = "TOOL_PARSE_ERROR"
    TURN_FAILED = "turn_failed"
    LIVE_INVALIDATED = "live_invalidated"
    RESIDENT_PRECOMMIT_ERROR = "resident_precommit_error"
    RESIDENT_POST_RESERVED_ERROR = "resident_post_reserved_error"


@dataclass(frozen=True, slots=True)
class OutcomeSpec:
    code: TerminalOutcomeCode
    http_status: int
    error_type: str
    retryable: bool
    auto_resend: bool
    preserve_acked_checkpoint: bool
    reset_header: str


def _spec(
    code: TerminalOutcomeCode,
    http_status: int,
    error_type: str,
    *,
    retryable: bool = False,
    reset_header: str = "",
) -> OutcomeSpec:
    return OutcomeSpec(
        code=code,
        http_status=http_status,
        error_type=error_type,
        retryable=retryable,
        auto_resend=False,
        preserve_acked_checkpoint=True,
        reset_header=reset_header,
    )


OUTCOME_TABLE: Final[Mapping[TerminalOutcomeCode, OutcomeSpec]] = MappingProxyType({
    spec.code: spec
    for spec in (
        _spec(TerminalOutcomeCode.COMPLETED, 200, ""),
        _spec(TerminalOutcomeCode.QUEUE_OVERFLOW, 503, "service_unavailable", retryable=True),
        _spec(TerminalOutcomeCode.QUEUE_TIMEOUT, 503, "timeout_error", retryable=True),
        _spec(TerminalOutcomeCode.SUBMISSION_UNKNOWN, 502, "upstream_error"),
        _spec(TerminalOutcomeCode.RESUME_CONFLICT, 409, "conflict_error", reset_header=RESUME_RESET_COLD),
        _spec(TerminalOutcomeCode.PROMPT_REWRITTEN, 409, "conflict_error", reset_header=RESUME_RESET_COLD),
        _spec(TerminalOutcomeCode.TOOL_PARSE_ERROR, 422, "invalid_request_error"),
        _spec(TerminalOutcomeCode.TURN_FAILED, 502, "upstream_error"),
        _spec(TerminalOutcomeCode.LIVE_INVALIDATED, 502, "upstream_error"),
        _spec(TerminalOutcomeCode.RESIDENT_PRECOMMIT_ERROR, 502, "upstream_error", retryable=True),
        _spec(TerminalOutcomeCode.RESIDENT_POST_RESERVED_ERROR, 502, "upstream_error"),
    )
})

_LEGACY_CODES: Final[Mapping[str, TerminalOutcomeCode]] = MappingProxyType({
    PREFIX_REWRITE_OUTCOME: TerminalOutcomeCode.PROMPT_REWRITTEN,
    "done": TerminalOutcomeCode.COMPLETED,
    "ok": TerminalOutcomeCode.COMPLETED,
    "tool_call_parse_error": TerminalOutcomeCode.TOOL_PARSE_ERROR,
    "tool_parse_error": TerminalOutcomeCode.TOOL_PARSE_ERROR,
    "claim_lost": TerminalOutcomeCode.RESUME_CONFLICT,
    "epoch_stale": TerminalOutcomeCode.RESUME_CONFLICT,
})


@dataclass(frozen=True, slots=True)
class TerminalOutcomeRecord:
    schema_version: str
    code: TerminalOutcomeCode
    http_status: int
    error_type: str
    retryable: bool
    auto_resend: bool
    preserve_acked_checkpoint: bool
    headers: tuple[tuple[str, str], ...]
    operation_id: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if self.code is not TerminalOutcomeCode.COMPLETED and self.http_status == 200:
            raise ValueError("An error outcome cannot have HTTP status 200")

    def headers_dict(self) -> dict[str, str]:
        return dict(self.headers)

    def to_wire_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "schema_version": self.schema_version,
            "code": self.code.value,
            "http_status": self.http_status,
            "error_type": self.error_type,
            "retryable": self.retryable,
            "auto_resend": self.auto_resend,
            "preserve_acked_checkpoint": self.preserve_acked_checkpoint,
            "headers": self.headers_dict(),
            "operation_id": self.operation_id,
            "detail": self.detail,
        }
        if self.code is TerminalOutcomeCode.COMPLETED:
            result["status"] = "ok"
        else:
            result["error"] = {
                "type": self.error_type,
                "code": self.code.value,
                "message": self.detail or self.code.value,
            }
        return result


def resolve_outcome(
    code: TerminalOutcomeCode,
    *,
    operation_id: str = "",
    detail: str = "",
    v2_enabled: bool = True,
) -> TerminalOutcomeRecord:
    spec = OUTCOME_TABLE[code]
    headers = ((RESUME_RESET_HEADER, spec.reset_header),) if spec.reset_header else ()
    return TerminalOutcomeRecord(
        schema_version=RESUME_SCHEMA_V2 if v2_enabled else RESUME_SCHEMA_V1,
        code=spec.code,
        http_status=spec.http_status,
        error_type=spec.error_type,
        retryable=spec.retryable,
        auto_resend=spec.auto_resend,
        preserve_acked_checkpoint=spec.preserve_acked_checkpoint,
        headers=headers,
        operation_id=operation_id,
        detail=detail,
    )


def _read_code(raw: Mapping[str, object]) -> TerminalOutcomeCode:
    for key in ("code", "outcome_code", "reason", "state"):
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            return TerminalOutcomeCode.TURN_FAILED
        if not value:
            continue
        legacy_code = _LEGACY_CODES.get(value)
        if legacy_code is not None:
            return legacy_code
        try:
            return TerminalOutcomeCode(value)
        except ValueError:
            return TerminalOutcomeCode.TURN_FAILED
    return TerminalOutcomeCode.TURN_FAILED


def parse_turn_record(raw: Mapping[str, object]) -> TerminalOutcomeRecord:
    """Читает обе версии записи и восстанавливает параметры исхода по коду."""
    schema_version = raw.get("schema_version")
    operation_id = raw.get("operation_id")
    detail = raw.get("detail")
    return resolve_outcome(
        _read_code(raw),
        operation_id=operation_id if isinstance(operation_id, str) else "",
        detail=detail if isinstance(detail, str) else "",
        v2_enabled=isinstance(schema_version, str) and schema_version == RESUME_SCHEMA_V2,
    )


def classify_resume_decision_v2(
    reason: str, *, has_acked_checkpoint: bool
) -> TerminalOutcomeCode | None:
    if reason == "prompt_rewritten":
        return TerminalOutcomeCode.PROMPT_REWRITTEN if has_acked_checkpoint else None
    if reason in ("claim_lost", "epoch_stale", "resume_conflict"):
        return TerminalOutcomeCode.RESUME_CONFLICT
    if reason in ("echo_mismatch", "empty_delta"):
        return TerminalOutcomeCode.RESUME_CONFLICT if has_acked_checkpoint else None
    if reason in ("turn_failed", "guard_rejected"):
        return TerminalOutcomeCode.TURN_FAILED
    return None


class ResumeV2ConflictError(RuntimeError):
    def __init__(self, outcome: TerminalOutcomeRecord) -> None:
        super().__init__(outcome.detail or outcome.code.value)
        self.outcome: TerminalOutcomeRecord = outcome
        self.headers: dict[str, str] = outcome.headers_dict()


class SubmissionUnknownError(RuntimeError):
    def __init__(self, outcome: TerminalOutcomeRecord) -> None:
        super().__init__(outcome.detail or outcome.code.value)
        self.outcome: TerminalOutcomeRecord = outcome
        self.headers: dict[str, str] = outcome.headers_dict()


class LedgerBlockedError(RuntimeError):
    def __init__(self, outcome: TerminalOutcomeRecord, submit_count: int) -> None:
        super().__init__(outcome.detail or outcome.code.value)
        self.outcome: TerminalOutcomeRecord = outcome
        self.headers: dict[str, str] = outcome.headers_dict()
        self.submit_count: int = submit_count


class LedgerAlreadyCompletedError(RuntimeError):
    def __init__(self, outcome: TerminalOutcomeRecord, submit_count: int) -> None:
        super().__init__(outcome.detail or outcome.code.value)
        self.outcome: TerminalOutcomeRecord = outcome
        self.headers: dict[str, str] = outcome.headers_dict()
        self.submit_count: int = submit_count
