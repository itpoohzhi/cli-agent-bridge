"""Deterministic, in-memory tests for retention evidence and proof routing."""

import ast
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import product
from pathlib import Path
from typing import cast

from core.stdio_resident import retention_proof_router as router
from core.stdio_resident.retention_config import (
    DriverSyncPort,
    PreTurnVeto,
    RawCursorObservation,
    ResetObservation,
)
from core.stdio_resident.retention_contract import (
    Capability,
    Check,
    Disposition,
    Integrity,
    LifecycleStop,
    Outcome,
    Presence,
    ProofKind,
    Reason,
    RetentionPolicy,
    Termination,
    classify_turn,
    decide_retention,
)
from core.stdio_resident.retention_proof_router import (
    CursorState,
    RawTurnSignals,
    RoutedProof,
    TurnLedger,
    build_turn_facts,
    is_thinking_only_eligible,
    resolve_output_tokens,
    route_passive_proof,
    route_reset_proof,
)


@dataclass(frozen=True)
class _Validator:
    reason: str = ""

    def validate_cursor_observation(self, obs: RawCursorObservation) -> tuple[bool, str]:
        return not self.reason, self.reason

    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]:
        return not self.reason, self.reason


def _port(reason: str = "") -> DriverSyncPort:
    return cast(DriverSyncPort, cast(object, _Validator(reason)))


def _policy(enabled: bool = True) -> RetentionPolicy:
    return RetentionPolicy(
        allow_thinking_only=enabled,
        max_non_answer_streak=8,
        max_output_tokens=8,
        capabilities=frozenset({Capability.RESUMABLE_CURSOR}),
    )


_LEDGER = TurnLedger()
_TICKET = _LEDGER.issue_ticket(epoch=2, driver_id="stub", wire_session_id="s")
_CURSOR = RawCursorObservation(
    driver_id="stub", wire_session_id="s", wire_turn_id="t", before_cursor="a", after_cursor="b",
    terminal_confirmed=True,
)
_RESET = ResetObservation(
    driver_id="stub", ack_ok=True, resource_distinct=True, old_resource_id="old", new_resource_id="new",
)


def _thinking_cases() -> Iterator[RawTurnSignals]:
    for termination, integrity in product(Termination, Integrity):
        signals = RawTurnSignals(
            visible_text="  ", tool_calls_count=0, reasoning_present=True,
            termination=termination, integrity=integrity, transport_ok=True,
            isolation_ok=True, auxiliary_lane_clean=True, total_output_tokens=1,
        )
        if classify_turn(build_turn_facts(_TICKET, signals)) is Outcome.THINKING_ONLY:
            yield signals


def _route(
    signals: RawTurnSignals, obs: RawCursorObservation | None = _CURSOR,
    *, reason: str = "", cursor_enabled: bool = True,
) -> RoutedProof:
    policy = _policy()
    if not cursor_enabled:
        policy = replace(policy, capabilities=frozenset())
    return route_passive_proof(
        _TICKET, build_turn_facts(_TICKET, signals), policy, _port(reason), obs, _LEDGER,
    )


class TestLedger(unittest.TestCase):
    def test_monotonic_and_concurrent(self) -> None:
        ledger = TurnLedger()

        def issue(epoch: int) -> int:
            return ledger.issue_ticket(epoch=epoch, driver_id="d", wire_session_id="s").turn.seq

        self.assertEqual((issue(3), issue(0)), (1, 2))
        for invalid in (-1, True, False):
            with self.assertRaises(ValueError):
                issue(invalid)
        with ThreadPoolExecutor(max_workers=8) as pool:
            sequences = list(pool.map(issue, range(128)))
        self.assertEqual(sorted(sequences), list(range(3, 131)))

    def test_digest_framing_and_identity(self) -> None:
        ledger = TurnLedger()
        ticket = ledger.issue_ticket(epoch=3, driver_id="é", wire_session_id="s")
        digest = ledger.compute_cursor_digest
        expected = sha256("19:retention-cursor-v1|2:é|1:s|1:3|1:1|2:ab|1:c|".encode())
        self.assertEqual(digest(ticket, "ab", "c"), expected.hexdigest())
        self.assertNotEqual(digest(ticket, "ab", "c"), digest(ticket, "a", "bc"))
        other = ledger.issue_ticket(epoch=3, driver_id="é", wire_session_id="s")
        self.assertNotEqual(digest(ticket, "a", "b"), digest(other, "a", "b"))
        for blank in ("", " \t"):
            with self.assertRaises(ValueError):
                digest(ticket, blank, "c")
            with self.assertRaises(ValueError):
                digest(ticket, "t", blank)
            with self.assertRaises(ValueError):
                digest(replace(ticket, wire_session_id=blank), "t", "c")


class TestEvidence(unittest.TestCase):
    def test_token_resolution(self) -> None:
        counters = RawTurnSignals(visible_tokens=2, reasoning_tokens=3)
        self.assertIsNone(resolve_output_tokens(counters))
        distinct = replace(counters, tokens_non_overlapping=True)
        self.assertEqual(resolve_output_tokens(distinct), 5)
        for total in (0, 4):
            self.assertEqual(resolve_output_tokens(replace(distinct, total_output_tokens=total)), total)
        for invalid in (True, False, -1):
            self.assertIsNone(resolve_output_tokens(replace(distinct, visible_tokens=invalid)))
            self.assertIsNone(resolve_output_tokens(replace(distinct, reasoning_tokens=invalid)))
            self.assertIsNone(resolve_output_tokens(replace(distinct, total_output_tokens=invalid)))

    def test_unknown_and_negative_evidence(self) -> None:
        raw = RawTurnSignals(visible_text=" \n", transport_ok=False, isolation_ok=True)
        for count in (None, -1, True, False):
            facts = build_turn_facts(_TICKET, replace(raw, tool_calls_count=count))
            self.assertIs(facts.visible, Presence.ABSENT)
            self.assertIs(facts.tools, Presence.UNKNOWN)
            self.assertIs(facts.reasoning, Presence.UNKNOWN)
            self.assertIs(facts.auxiliary_lane, Check.UNKNOWN)
            self.assertIs(facts.transport, Check.BAD)
            self.assertIs(facts.isolation, Check.OK)
        unknown = build_turn_facts(_TICKET, RawTurnSignals())
        self.assertIs(unknown.visible, Presence.UNKNOWN)
        self.assertIsNone(unknown.non_answer_streak)

    def test_streak_and_disconnect(self) -> None:
        base = next(_thinking_cases())
        for previous, expected in ((-2, 1), (0, 1), (3, 4)):
            raw = replace(base, prev_non_answer_streak=previous)
            self.assertEqual(build_turn_facts(_TICKET, raw).non_answer_streak, expected)
        for raw in (replace(base, visible_text="answer"), replace(base, tool_calls_count=1)):
            facts = build_turn_facts(_TICKET, replace(raw, prev_non_answer_streak=5))
            self.assertEqual(facts.non_answer_streak, 0)
        for stop in LifecycleStop:
            raw = replace(base, lifecycle_stop=stop, client_disconnected=True)
            self.assertIs(build_turn_facts(_TICKET, raw).lifecycle_stop, LifecycleStop.DISCONNECTED)
            self.assertEqual(_route(raw), RoutedProof(router.no_proof(), CursorState.NONE))


class TestRouting(unittest.TestCase):
    def test_legacy_and_passive_mismatch(self) -> None:
        base = next(_thinking_cases())
        for raw in (replace(base, visible_text="answer"), replace(base, tool_calls_count=1)):
            for obs, state in ((_CURSOR, CursorState.MATCH), (None, CursorState.NONE)):
                result = _route(raw, obs)
                self.assertIs(result.proof.kind, ProofKind.LEGACY_CURRENT)
                self.assertEqual(result.proof.turn, _TICKET.turn)
                self.assertIs(result.cursor_state, state)
            mismatch = _route(raw, replace(_CURSOR, wire_session_id="other"))
            self.assertIs(mismatch.proof.kind, ProofKind.NONE)
            self.assertIs(mismatch.cursor_state, CursorState.MISMATCH)
            self.assertEqual(mismatch.veto_reason, "cursor_session_mismatch")
            invalid = _route(raw, reason="rejected")
            self.assertIs(invalid.cursor_state, CursorState.INVALID)
            self.assertEqual(invalid.veto_reason, "rejected")

    def test_thinking_cursor(self) -> None:
        raw = next(_thinking_cases())
        result = _route(raw)
        self.assertIs(result.proof.kind, ProofKind.CURRENT_CURSOR)
        self.assertEqual(result.proof.turn, _TICKET.turn)
        self.assertIs(result.cursor_state, CursorState.MATCH)
        self.assertEqual(result.proof.cursor_digest, _LEDGER.compute_cursor_digest(_TICKET, "t", "b"))
        for obs in (
            replace(_CURSOR, terminal_confirmed=False), replace(_CURSOR, after_cursor="a"),
            replace(_CURSOR, after_cursor=""), replace(_CURSOR, after_cursor="  "),
            replace(_CURSOR, wire_session_id="other"), replace(_CURSOR, wire_turn_id=""),
        ):
            rejected = _route(raw, obs)
            self.assertIs(rejected.proof.kind, ProofKind.NONE)
            self.assertIs(rejected.cursor_state, CursorState.INVALID)
        self.assertEqual(_route(raw, reason="bad").veto_reason, "bad")
        for absent in (_route(raw, None), _route(raw, cursor_enabled=False), _route(RawTurnSignals())):
            self.assertEqual(absent, RoutedProof(router.no_proof(), CursorState.NONE))

    def test_reset_requires_new_acknowledged_resource(self) -> None:
        accepted = route_reset_proof(_TICKET, _port(), _RESET)
        self.assertIs(accepted.proof.kind, ProofKind.RESET_ACK)
        self.assertEqual(accepted.proof.turn, _TICKET.turn)
        self.assertIs(accepted.cursor_state, CursorState.MATCH)
        for obs in (
            replace(_RESET, new_resource_id=""), replace(_RESET, new_resource_id="  "),
            replace(_RESET, new_resource_id="old"), replace(_RESET, ack_ok=False),
            replace(_RESET, resource_distinct=False),
        ):
            rejected = route_reset_proof(_TICKET, _port(), obs)
            self.assertIs(rejected.proof.kind, ProofKind.NONE)
            self.assertIs(rejected.cursor_state, CursorState.INVALID)
        rejected = route_reset_proof(_TICKET, _port("bad_ack"), _RESET)
        self.assertEqual(rejected.veto_reason, "bad_ack")
        self.assertIs(rejected.proof.kind, ProofKind.NONE)

    def test_eligibility_matches_frozen_decision(self) -> None:
        ack = route_reset_proof(_TICKET, _port(), _RESET).proof
        allowed = PreTurnVeto(allowed=True, reason="")
        reasons: set[Reason] = set()
        accepted = False
        for base in _thinking_cases():
            for enabled, raw in (
                (True, base), (False, base), (True, replace(base, total_output_tokens=None)),
                (True, replace(base, prev_non_answer_streak=100)),
            ):
                facts = build_turn_facts(_TICKET, raw)
                policy = _policy(enabled)
                gate = replace(policy, capabilities=frozenset({Capability.FRESH_RESET}))
                decision = decide_retention(facts, gate, ack)
                keep = decision.disposition is Disposition.KEEP_FRESH_ONLY
                expected = (keep, "" if keep else decision.reason.value)
                self.assertEqual(is_thinking_only_eligible(facts, policy, allowed), expected)
                accepted |= keep
                reasons.add(decision.reason)
        self.assertTrue(accepted)
        for reason in (Reason.LIMIT_EXCEEDED, Reason.INCOMPLETE_EVIDENCE, Reason.EXTENSION_DISABLED):
            self.assertIn(reason, reasons)
        facts = build_turn_facts(_TICKET, RawTurnSignals())
        for reason in ("", "blocked"):
            veto = PreTurnVeto(allowed=False, reason=reason)
            result = is_thinking_only_eligible(facts, _policy(), veto)
            self.assertEqual(result, (False, reason or "pre_turn_veto"))

    def test_module_constraints(self) -> None:
        source = Path(router.__file__).read_text(encoding="utf-8")
        self.assertLessEqual(len(source.splitlines()), 300)
        for forbidden in ("codex", "muse"):
            self.assertNotIn(forbidden, source.lower())
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                self.assertLessEqual(length, 40, node.name)
