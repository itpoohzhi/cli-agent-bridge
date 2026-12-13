"""W5: строгая идентичность сессии и атомарная проверка call_id батча."""

from dataclasses import FrozenInstanceError, replace

import pytest

from core import hot_session_retention_policy as retention
from core import tool_call_recovery_policy as recovery
from core.transport_failure_contracts import (
    DeliveryFacts,
    FailureKind,
    HotSessionFacts as LegacyHotSessionFacts,
    ParsedToolCall,
    StepRecord,
    TurnStepsSnapshot,
)

_FIELDS = (
    "model", "effective_effort", "cwd", "tools_hash", "gateway",
    "account_slot", "binary_sha_catalog_epoch",
)


def _identity() -> retention.HotSessionIdentity:
    return retention.HotSessionIdentity(
        "model-a", "high", "/workspace", "tools-digest", "gateway-a", "slot-a", "sha:epoch-a",
    )


def _facts() -> retention.HotSessionFacts:
    return retention.HotSessionFacts(
        FailureKind.NETWORK_TRANSIENT, 0, "-",
        expected_identity=_identity(), actual_identity=_identity(),
    )


def test_complete_matching_identity_retains_session() -> None:
    assert retention.identities_compatible(_identity(), _identity())
    assert retention.should_retain_hot_session(_facts()).retain


@pytest.mark.parametrize("field", _FIELDS)
def test_each_identity_component_mismatch_discards_session(field: str) -> None:
    actual = replace(_identity(), **{field: "changed"})
    assert not retention.identities_compatible(_identity(), actual)
    result = retention.should_retain_hot_session(replace(_facts(), actual_identity=actual))
    assert (result.retain, result.reason) == (False, "identity_mismatch")


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("empty", [None, "", " \t"])
@pytest.mark.parametrize("side", ["expected_identity", "actual_identity"])
def test_missing_identity_component_fails_closed(field: str, empty: str | None, side: str) -> None:
    incomplete = replace(_identity(), **{field: empty})
    assert not retention.identities_compatible(incomplete, incomplete)
    result = retention.should_retain_hot_session(replace(_facts(), **{side: incomplete}))
    assert (result.retain, result.reason) == (False, "identity_uncertain")


@pytest.mark.parametrize("side", ["expected_identity", "actual_identity"])
def test_one_missing_identity_discards_session(side: str) -> None:
    assert not retention.identities_compatible(None, _identity())
    assert not retention.identities_compatible(_identity(), None)
    result = retention.should_retain_hot_session(replace(_facts(), **{side: None}))
    assert (result.retain, result.reason) == (False, "identity_uncertain")


@pytest.mark.parametrize("certainty", ["mutated", "uncertain", "unknown", ""])
def test_mutation_or_uncertainty_never_retains_session(certainty: str) -> None:
    result = retention.should_retain_hot_session(replace(_facts(), mutation_certainty=certainty))
    assert not result.retain
    assert "mutation" in result.reason


def test_legacy_facts_keep_existing_behavior_and_defaults() -> None:
    legacy = LegacyHotSessionFacts(FailureKind.NETWORK_TRANSIENT, 0, "-")
    extended = retention.HotSessionFacts(legacy.kind, legacy.turns, legacy.conversation)
    assert extended.mutation_certainty == "unmutated"
    assert extended.expected_identity is extended.actual_identity is None
    assert retention.should_retain_hot_session(legacy) == retention.should_retain_hot_session(extended)
    assert retention.should_retain_hot_session(legacy).retain


def test_identity_and_extended_facts_are_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(_identity(), "model", "other")
    with pytest.raises(FrozenInstanceError):
        setattr(_facts(), "mutation_certainty", "mutated")


class _Parser:
    def __init__(self, calls: tuple[ParsedToolCall, ...]) -> None:
        self.calls = calls
        self.invocations = 0

    def parse_all(self, text: str) -> tuple[ParsedToolCall, ...]:
        self.invocations += 1
        return self.calls


def _snapshot(*, attempted: bool = False, complete: bool = True) -> TurnStepsSnapshot:
    return TurnStepsSnapshot((
        StepRecord(0, "error", "functionCall error"),
        StepRecord(1, "planner", "strict parser input", complete=complete),
    ), recovery_attempted=attempted)


def _call(call_id: str = "id-a", args: str = '{"a":1,"b":2}', name: str = "read") -> ParsedToolCall:
    return ParsedToolCall(call_id, name, args)


def test_distinct_call_ids_preserve_both_identical_calls() -> None:
    calls = (_call(), _call("id-b"))
    assert recovery.validate_batch_call_ids(calls)
    result = recovery.evaluate_recovery(_snapshot(), _Parser(calls))
    assert result.recovered and result.calls == calls


def test_same_id_and_canonical_args_deduplicate() -> None:
    calls = (_call(), _call(args='{ "b": 2, "a": 1 }'))
    assert recovery.validate_batch_call_ids(calls)
    result = recovery.evaluate_recovery(_snapshot(), _Parser(calls))
    assert result.recovered and result.calls == calls[:1]


@pytest.mark.parametrize("conflict", [_call(args='{"a":9}'), _call(name="write")])
@pytest.mark.parametrize("anonymous", [False, True])
def test_conflicting_call_id_rejects_entire_batch(conflict: ParsedToolCall, anonymous: bool) -> None:
    calls = (_call(), _call("id-b"), conflict)
    if anonymous:
        calls += (_call(""),)
    assert not recovery.validate_batch_call_ids(calls)
    result = recovery.evaluate_recovery(_snapshot(), _Parser(calls))
    assert (result.recovered, result.calls, result.reason) == (False, (), "conflicting_call_id")


@pytest.mark.parametrize("facts", [DeliveryFacts(content_bytes=1), DeliveryFacts(tool_calls=1), DeliveryFacts(tool_events=1)])
def test_already_delivered_denies_before_parsing(facts: DeliveryFacts) -> None:
    parser = _Parser((_call(),))
    result = recovery.evaluate_recovery(_snapshot(), parser, facts)
    assert (result.recovered, result.calls, result.reason) == (False, (), "client_output_already_delivered")
    assert parser.invocations == 0


def test_recovery_is_once_per_turn() -> None:
    parser = _Parser((_call(),))
    snapshot = _snapshot()
    assert recovery.evaluate_recovery(snapshot, parser).recovered
    result = recovery.evaluate_recovery(replace(snapshot, recovery_attempted=True), parser)
    assert (result.recovered, result.calls, result.reason) == (False, (), "once_per_turn")
    assert parser.invocations == 1


def test_incomplete_candidate_denies_before_parsing() -> None:
    parser = _Parser((_call(),))
    result = recovery.evaluate_recovery(_snapshot(complete=False), parser)
    assert (result.recovered, result.calls, result.reason) == (False, (), "candidate_incomplete")
    assert parser.invocations == 0


def test_ambiguous_anonymous_calls_stay_denied() -> None:
    calls = (_call(""),) * 3
    result = recovery.evaluate_recovery(_snapshot(), _Parser(calls))
    assert (result.recovered, result.calls, result.reason) == (False, (), "ambiguous_multiplicity")
