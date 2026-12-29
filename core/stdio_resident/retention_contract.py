from dataclasses import dataclass
from enum import Enum


class Presence(str, Enum):
    PRESENT = "present"
    ABSENT = "absent"
    UNKNOWN = "unknown"


class Check(str, Enum):
    OK = "ok"
    BAD = "bad"
    UNKNOWN = "unknown"


class Outcome(str, Enum):
    ANSWER = "answer"
    TOOL_CALLS = "tool_calls"
    THINKING_ONLY = "thinking_only"
    EMPTY = "empty"
    UNKNOWN = "unknown"


class Termination(str, Enum):
    CLEAN = "clean"
    TRUNCATED = "truncated"
    RUNAWAY = "runaway"
    FAILED = "failed"
    UNKNOWN = "unknown"


class Integrity(str, Enum):
    COMPLETE = "complete"
    MALFORMED = "malformed"
    DROPPED = "dropped"
    UNKNOWN = "unknown"


class ProofKind(str, Enum):
    NONE = "none"
    LEGACY_CURRENT = "legacy_current"
    CURRENT_CURSOR = "current_cursor"
    RESET_ACK = "reset_ack"


class Disposition(str, Enum):
    RETIRE = "retire"
    KEEP_RESUMABLE = "keep_resumable"
    KEEP_FRESH_ONLY = "keep_fresh_only"


class LifecycleStop(str, Enum):
    OWNERSHIP_LOST = "ownership_lost"
    DRAINING = "draining"
    DISABLED = "disabled"
    CANCELLED = "cancelled"
    DISCONNECTED = "disconnected"


class Capability(str, Enum):
    RESUMABLE_CURSOR = "resumable_cursor"
    FRESH_RESET = "fresh_reset"


class Reason(str, Enum):
    OWNERSHIP_LOST = "ownership_lost"
    DRAINING = "draining"
    DISABLED = "disabled"
    CANCELLED = "cancelled"
    DISCONNECTED = "disconnected"
    TRUNCATED = "truncated"
    RUNAWAY = "runaway"
    FAILED = "failed"
    MALFORMED = "malformed"
    DROPPED = "dropped"
    TRANSPORT_BAD = "transport_bad"
    ISOLATION_BAD = "isolation_bad"
    LANE_POISONED = "lane_poisoned"
    EMPTY = "empty"
    STALE_PROOF = "stale_proof"
    NO_CHECKPOINT = "no_checkpoint"
    OUTCOME_UNKNOWN = "outcome_unknown"
    EXTENSION_DISABLED = "extension_disabled"
    INCOMPLETE_EVIDENCE = "incomplete_evidence"
    LIMIT_EXCEEDED = "limit_exceeded"
    CAPABILITY_UNPROVEN = "capability_unproven"
    LEGACY_CHECKPOINT = "legacy_checkpoint"
    CURRENT_CURSOR = "current_cursor"
    RESET_ACK = "reset_ack"


@dataclass(frozen=True, slots=True)
class TurnRef:
    epoch: int
    seq: int


@dataclass(frozen=True, slots=True)
class TurnRetentionFacts:
    turn: TurnRef
    visible: Presence = Presence.UNKNOWN
    tools: Presence = Presence.UNKNOWN
    reasoning: Presence = Presence.UNKNOWN
    termination: Termination = Termination.UNKNOWN
    integrity: Integrity = Integrity.UNKNOWN
    lifecycle_stop: LifecycleStop | None = None
    transport: Check = Check.UNKNOWN
    isolation: Check = Check.UNKNOWN
    auxiliary_lane: Check = Check.UNKNOWN
    output_tokens: int | None = None
    non_answer_streak: int | None = None


@dataclass(frozen=True, slots=True)
class SyncProof:
    kind: ProofKind = ProofKind.NONE
    turn: TurnRef | None = None
    cursor_digest: str = ""


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    allow_thinking_only: bool = False
    max_non_answer_streak: int | None = None
    max_output_tokens: int | None = None
    capabilities: frozenset[Capability] = frozenset()


@dataclass(frozen=True, slots=True)
class RetentionDecision:
    outcome: Outcome
    disposition: Disposition
    reason: Reason
    additional_reasons: tuple[Reason, ...] = ()


def classify_turn(facts: TurnRetentionFacts) -> Outcome:
    if facts.tools is Presence.PRESENT:
        return Outcome.TOOL_CALLS
    if facts.visible is Presence.PRESENT:
        return Outcome.ANSWER
    if (
        facts.integrity is Integrity.COMPLETE
        and facts.tools is Presence.ABSENT
        and facts.visible is Presence.ABSENT
    ):
        if facts.reasoning is Presence.PRESENT:
            return Outcome.THINKING_ONLY
        if facts.reasoning is Presence.ABSENT:
            return Outcome.EMPTY
    return Outcome.UNKNOWN


def _is_nonneg_int(val: object) -> bool:
    return type(val) is int and val >= 0


def _is_pos_int(val: object) -> bool:
    return type(val) is int and val >= 1


def _has_complete_evidence(facts: TurnRetentionFacts) -> bool:
    checks = (facts.transport, facts.isolation, facts.auxiliary_lane)
    return (
        facts.termination is Termination.CLEAN
        and facts.integrity is Integrity.COMPLETE
        and all(check is Check.OK for check in checks)
    )


def _decide_thinking_only(
    facts: TurnRetentionFacts, policy: RetentionPolicy, proof: SyncProof
) -> RetentionDecision:
    outcome = Outcome.THINKING_ONLY
    retire = Disposition.RETIRE
    if not policy.allow_thinking_only:
        return RetentionDecision(outcome, retire, Reason.EXTENSION_DISABLED)
    tokens, streak = facts.output_tokens, facts.non_answer_streak
    token_limit, streak_limit = policy.max_output_tokens, policy.max_non_answer_streak
    if (
        not _has_complete_evidence(facts)
        or not _is_nonneg_int(tokens)
        or not _is_nonneg_int(token_limit)
        or not _is_pos_int(streak)
        or not _is_pos_int(streak_limit)
    ):
        return RetentionDecision(outcome, retire, Reason.INCOMPLETE_EVIDENCE)
    assert tokens is not None and token_limit is not None
    assert streak is not None and streak_limit is not None
    if tokens > token_limit or streak > streak_limit:
        return RetentionDecision(outcome, retire, Reason.LIMIT_EXCEEDED)
    if proof.kind is ProofKind.CURRENT_CURSOR:
        digest = proof.cursor_digest
        if not (isinstance(digest, str) and bool(digest.strip())):
            return RetentionDecision(outcome, retire, Reason.INCOMPLETE_EVIDENCE)
        if Capability.RESUMABLE_CURSOR not in policy.capabilities:
            return RetentionDecision(outcome, retire, Reason.CAPABILITY_UNPROVEN)
        return RetentionDecision(
            outcome, Disposition.KEEP_RESUMABLE, Reason.CURRENT_CURSOR
        )
    if proof.kind is ProofKind.RESET_ACK:
        if Capability.FRESH_RESET not in policy.capabilities:
            return RetentionDecision(outcome, retire, Reason.CAPABILITY_UNPROVEN)
        return RetentionDecision(outcome, Disposition.KEEP_FRESH_ONLY, Reason.RESET_ACK)
    return RetentionDecision(outcome, retire, Reason.NO_CHECKPOINT)


def _retirement_defects(
    facts: TurnRetentionFacts, outcome: Outcome, proof: SyncProof
) -> tuple[Reason, ...]:
    defects: list[Reason] = []
    if facts.lifecycle_stop is not None:
        defects.append(Reason(facts.lifecycle_stop.value))
    termination = facts.termination
    if termination in (Termination.TRUNCATED, Termination.RUNAWAY, Termination.FAILED):
        defects.append(Reason(termination.value))
    if facts.integrity in (Integrity.MALFORMED, Integrity.DROPPED):
        defects.append(Reason(facts.integrity.value))
    if facts.transport == Check.BAD:
        defects.append(Reason.TRANSPORT_BAD)
    if facts.isolation == Check.BAD:
        defects.append(Reason.ISOLATION_BAD)
    if facts.auxiliary_lane == Check.BAD:
        defects.append(Reason.LANE_POISONED)
    if outcome is Outcome.EMPTY:
        defects.append(Reason.EMPTY)
    if proof.kind != ProofKind.NONE and proof.turn != facts.turn:
        defects.append(Reason.STALE_PROOF)
    return tuple(dict.fromkeys(defects))


def decide_retention(
    facts: TurnRetentionFacts, policy: RetentionPolicy, proof: SyncProof
) -> RetentionDecision:
    outcome = classify_turn(facts)
    retire, resumable = Disposition.RETIRE, Disposition.KEEP_RESUMABLE
    defects = _retirement_defects(facts, outcome, proof)
    if defects:
        return RetentionDecision(outcome, retire, defects[0], defects[1:])
    if outcome is Outcome.THINKING_ONLY:
        return _decide_thinking_only(facts, policy, proof)
    if outcome is Outcome.UNKNOWN:
        return RetentionDecision(outcome, retire, Reason.OUTCOME_UNKNOWN)
    answered = outcome in (Outcome.ANSWER, Outcome.TOOL_CALLS)
    if proof.kind is ProofKind.LEGACY_CURRENT and answered:
        if not _has_complete_evidence(facts):
            return RetentionDecision(outcome, retire, Reason.INCOMPLETE_EVIDENCE)
        return RetentionDecision(outcome, resumable, Reason.LEGACY_CHECKPOINT)
    # Cursor and reset proofs are not checkpoints for answers or tool calls.
    return RetentionDecision(outcome, retire, Reason.NO_CHECKPOINT)


def build_turn_telemetry_event(
    decision: RetentionDecision, facts: TurnRetentionFacts, *, correlation_id: str = ""
) -> dict[str, object]:
    return {
        "correlation_id": correlation_id,
        "epoch": facts.turn.epoch,
        "seq": facts.turn.seq,
        "outcome": decision.outcome.value,
        "disposition": decision.disposition.value,
        "reason": decision.reason.value,
        "additional_reasons": [reason.value for reason in decision.additional_reasons],
        "output_tokens": facts.output_tokens,
        "non_answer_streak": facts.non_answer_streak,
    }
