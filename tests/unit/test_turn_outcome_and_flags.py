"""Unit tests for the turn outcome contract and the resident chunking guard."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from core.agy_turn_policy import (
    RESIDENT_CHUNKING_HARD_DISABLED,
    resolve_turn_policy,
)
from core.turn_outcome_contract import (
    DEFAULT_REDACTED_TAIL_MAX_BYTES,
    MAX_REDACTED_TAIL_BYTES,
    MIN_REDACTED_TAIL_BYTES,
    TurnOutcome,
    format_turn_done_fields,
)

OPEN_TAG = chr(60) + "tool_call>"
CLOSE_TAG = chr(60) + "/tool_call>"
CHUNKING_KEY = "AGY_RESIDENT_CHUNKING_ENABLED"

EXPECTED_DONE_KEYS = {
    "request_id",
    "outcome_kind",
    "error_kind",
    "lane_state",
    "effective_json_repair_enabled",
    "isolation_mode",
    "reason_code",
    "secondary_reasons",
    "emitted_before_error",
    "redacted_tail",
}


def _malformed_outcome() -> TurnOutcome:
    return TurnOutcome(
        kind="malformed",
        request_id="request-1",
        error_kind="truncated",
        lane_state="cold",
        effective_json_repair_enabled=True,
        isolation_mode="off",
        reason_code="incomplete",
        secondary_reasons=("parser", "eof"),
        emitted_before_error=True,
        redacted_tail="open=1 close=0 unclosed=1",
    )


def _bool_resolver(
    key: str,
    env: Mapping[str, str],
    snapshot: Mapping[str, object] | None,
) -> tuple[bool, str]:
    if key == CHUNKING_KEY:
        return True, "env"
    return False, "default"


def test_redacted_tail_limits() -> None:
    assert MIN_REDACTED_TAIL_BYTES == 64
    assert MAX_REDACTED_TAIL_BYTES == 512
    assert DEFAULT_REDACTED_TAIL_MAX_BYTES == 512


def test_default_redacted_tail_limit_is_within_bounds() -> None:
    assert MIN_REDACTED_TAIL_BYTES <= DEFAULT_REDACTED_TAIL_MAX_BYTES
    assert DEFAULT_REDACTED_TAIL_MAX_BYTES <= MAX_REDACTED_TAIL_BYTES


def test_turn_outcome_keeps_constructor_values() -> None:
    outcome = _malformed_outcome()

    assert outcome.kind == "malformed"
    assert outcome.request_id == "request-1"
    assert outcome.error_kind == "truncated"
    assert outcome.lane_state == "cold"
    assert outcome.effective_json_repair_enabled is True
    assert outcome.isolation_mode == "off"
    assert outcome.reason_code == "incomplete"
    assert outcome.secondary_reasons == ("parser", "eof")
    assert outcome.emitted_before_error is True
    assert outcome.redacted_tail == "open=1 close=0 unclosed=1"


def test_turn_done_fields_have_exact_keys() -> None:
    fields = format_turn_done_fields(_malformed_outcome())

    assert set(fields) == EXPECTED_DONE_KEYS
    assert fields["outcome_kind"] == "malformed"


def test_turn_done_redacted_tail_has_no_raw_tool_tags() -> None:
    fields = format_turn_done_fields(_malformed_outcome())
    tail = str(fields["redacted_tail"])

    assert OPEN_TAG not in tail
    assert CLOSE_TAG not in tail


def test_resident_chunking_is_hard_disabled() -> None:
    assert RESIDENT_CHUNKING_HARD_DISABLED is True


@pytest.mark.parametrize("raw_value", ["1", "true"])
def test_hard_guard_overrides_chunking_env(raw_value: str) -> None:
    policy = resolve_turn_policy(
        {},
        {CHUNKING_KEY: raw_value},
        bool_resolver=_bool_resolver,
    )

    assert dict(policy.sources)[CHUNKING_KEY] == "hard_guard_off"
