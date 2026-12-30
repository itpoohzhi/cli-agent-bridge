"""Turn evidence normalization and the sole minting point for synchronization proofs."""

from dataclasses import dataclass, replace
from enum import Enum
from hashlib import sha256
from threading import Lock
from typing import TypeGuard

from core.stdio_resident.retention_config import (
    DriverSyncPort, DriverTurnContext as DriverTurnContext, PreTurnVeto,
    RawCursorObservation, ResetObservation,
)
from core.stdio_resident.retention_contract import (
    Capability, Check, Disposition, Integrity, LifecycleStop, Outcome, Presence,
    ProofKind, Reason as Reason, RetentionDecision, RetentionPolicy, SyncProof,
    Termination, TurnRef, TurnRetentionFacts, classify_turn, decide_retention,
)

would_retain = decide_retention


class CursorState(str, Enum):
    NONE = "none"
    MATCH = "match"
    MISMATCH = "mismatch"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class TurnTicket:
    turn: TurnRef
    driver_id: str
    wire_session_id: str
    previous_cursor: str


def _is_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class TurnLedger:
    """Share one ledger across all drivers and epochs in a process."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._next_seq: int = 0

    def issue_ticket(
        self, *, epoch: int, driver_id: str, wire_session_id: str,
        previous_cursor: str = "",
    ) -> TurnTicket:
        if not _is_count(epoch):
            raise ValueError("epoch must be a non-negative integer")
        with self._lock:
            self._next_seq += 1
            turn = TurnRef(epoch=epoch, seq=self._next_seq)
        return TurnTicket(turn, driver_id, wire_session_id, previous_cursor)

    def compute_cursor_digest(
        self, ticket: TurnTicket, wire_turn_id: str, raw_cursor: str,
    ) -> str:
        if not all(p.strip() for p in (ticket.wire_session_id, wire_turn_id, raw_cursor)):
            raise ValueError("session, turn and cursor must be non-blank")
        parts = (
            "retention-cursor-v1", ticket.driver_id, ticket.wire_session_id,
            str(ticket.turn.epoch), str(ticket.turn.seq), wire_turn_id, raw_cursor,
        )
        digest = sha256()
        for part in parts:
            digest.update(f"{len(part.encode('utf-8'))}:{part}|".encode("utf-8"))
        return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class RawTurnSignals:
    visible_text: str | None = None
    tool_calls_count: int | None = None
    reasoning_present: bool | None = None
    termination: Termination = Termination.UNKNOWN
    integrity: Integrity = Integrity.UNKNOWN
    transport_ok: bool | None = None
    isolation_ok: bool | None = None
    auxiliary_lane_clean: bool | None = None
    visible_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_output_tokens: int | None = None
    tokens_non_overlapping: bool = False
    client_disconnected: bool = False
    lifecycle_stop: LifecycleStop | None = None
    prev_non_answer_streak: int = 0


def resolve_output_tokens(signals: RawTurnSignals) -> int | None:
    total = signals.total_output_tokens
    if total is not None:
        return total if _is_count(total) else None
    visible, reasoning = signals.visible_tokens, signals.reasoning_tokens
    if signals.tokens_non_overlapping and _is_count(visible) and _is_count(reasoning):
        return visible + reasoning
    return None


def _presence(value: bool | None) -> Presence:
    if value is None:
        return Presence.UNKNOWN
    return Presence.PRESENT if value else Presence.ABSENT


def _check(value: bool | None) -> Check:
    if value is None:
        return Check.UNKNOWN
    return Check.OK if value else Check.BAD


def build_turn_facts(ticket: TurnTicket, signals: RawTurnSignals) -> TurnRetentionFacts:
    text, tools = signals.visible_text, signals.tool_calls_count
    stop = LifecycleStop.DISCONNECTED if signals.client_disconnected else signals.lifecycle_stop
    facts = TurnRetentionFacts(
        turn=ticket.turn,
        visible=_presence(bool(text.strip()) if text is not None else None),
        tools=_presence(tools > 0 if _is_count(tools) else None),
        reasoning=_presence(signals.reasoning_present),
        termination=signals.termination,
        integrity=signals.integrity,
        transport=_check(signals.transport_ok),
        isolation=_check(signals.isolation_ok),
        auxiliary_lane=_check(signals.auxiliary_lane_clean),
        output_tokens=resolve_output_tokens(signals),
        lifecycle_stop=stop,
        non_answer_streak=None,
    )
    outcome = classify_turn(facts)
    if outcome in (Outcome.ANSWER, Outcome.TOOL_CALLS):
        return replace(facts, non_answer_streak=0)
    if outcome is Outcome.THINKING_ONLY:
        return replace(facts, non_answer_streak=max(0, signals.prev_non_answer_streak) + 1)
    return facts


@dataclass(frozen=True, slots=True)
class RoutedProof:
    proof: SyncProof
    cursor_state: CursorState
    veto_reason: str = ""


def no_proof() -> SyncProof:
    return SyncProof(kind=ProofKind.NONE)


def _invalid(reason: str) -> RoutedProof:
    return RoutedProof(no_proof(), CursorState.INVALID, reason)


def is_thinking_only_eligible(
    facts: TurnRetentionFacts, policy: RetentionPolicy, veto: PreTurnVeto,
) -> tuple[bool, str]:
    if not veto.allowed:
        return False, veto.reason or "pre_turn_veto"
    if classify_turn(facts) is not Outcome.THINKING_ONLY:
        return False, "not_thinking_only"
    hypothetical = replace(policy, capabilities=frozenset({Capability.FRESH_RESET}))
    proof = SyncProof(kind=ProofKind.RESET_ACK, turn=facts.turn)
    decision: RetentionDecision = decide_retention(facts, hypothetical, proof)
    if decision.disposition is Disposition.KEEP_FRESH_ONLY:
        return True, ""
    return False, decision.reason.value


def route_passive_proof(
    ticket: TurnTicket, facts: TurnRetentionFacts, policy: RetentionPolicy,
    port: DriverSyncPort, obs: RawCursorObservation | None, ledger: TurnLedger,
) -> RoutedProof:
    empty = RoutedProof(no_proof(), CursorState.NONE)
    if facts.lifecycle_stop is LifecycleStop.DISCONNECTED:
        return empty
    outcome = classify_turn(facts)
    legacy = outcome in (Outcome.ANSWER, Outcome.TOOL_CALLS)
    if not legacy and (
        outcome is not Outcome.THINKING_ONLY
        or Capability.RESUMABLE_CURSOR not in policy.capabilities
    ):
        return empty
    if obs is not None:
        if obs.driver_id.strip().lower() != ticket.driver_id.strip().lower():
            return _invalid("cursor_driver_mismatch")
        valid, reason = port.validate_cursor_observation(obs)
        if not obs.terminal_confirmed or not valid:
            return _invalid(reason or "cursor_not_confirmed")
        if obs.wire_session_id != ticket.wire_session_id:
            state = CursorState.MISMATCH if legacy else CursorState.INVALID
            return RoutedProof(no_proof(), state, "cursor_session_mismatch")
    if legacy:
        state = CursorState.MATCH if obs is not None else CursorState.NONE
        return RoutedProof(SyncProof(kind=ProofKind.LEGACY_CURRENT, turn=ticket.turn), state)
    if obs is None:
        return empty
    prev = ticket.previous_cursor
    if prev and (obs.after_cursor == prev or (obs.before_cursor and obs.before_cursor != prev)):
        return _invalid("stale_previous_cursor")
    if not obs.after_cursor.strip() or obs.after_cursor == obs.before_cursor:
        return _invalid("cursor_not_advanced")
    try:
        digest = ledger.compute_cursor_digest(ticket, obs.wire_turn_id, obs.after_cursor)
    except ValueError:
        return _invalid("invalid_cursor_identity")
    proof = SyncProof(kind=ProofKind.CURRENT_CURSOR, turn=ticket.turn, cursor_digest=digest)
    return RoutedProof(proof, CursorState.MATCH)


def route_reset_proof(
    ticket: TurnTicket, port: DriverSyncPort, reset_obs: ResetObservation,
) -> RoutedProof:
    if reset_obs.driver_id.strip().lower() != ticket.driver_id.strip().lower():
        return _invalid("reset_driver_mismatch")
    if not reset_obs.old_resource_id.strip() or reset_obs.old_resource_id != ticket.wire_session_id:
        return _invalid("reset_session_mismatch")
    valid, reason = port.validate_reset_observation(reset_obs)
    if not valid or not reset_obs.ack_ok:
        return _invalid(reason or "reset_not_acknowledged")
    if (
        not reset_obs.resource_distinct
        or not reset_obs.new_resource_id.strip()
        or reset_obs.new_resource_id == reset_obs.old_resource_id
    ):
        return _invalid(reason or "reset_resource_not_distinct")
    proof = SyncProof(kind=ProofKind.RESET_ACK, turn=ticket.turn)
    return RoutedProof(proof, CursorState.MATCH)
