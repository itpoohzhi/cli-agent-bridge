"""SQ-WINDOW-001: the first post-restart/idle-gap traffic event must reopen a window.

Regression for the production incident: a pair restored with ``version=5503``,
``samples=()``, ``window_incomplete_until_s=0`` wrongly let a *complete-window*
rate evaluation fire on the 4th consecutive failure, instead of waiting for the
sparse-failure fallback's ``failure_threshold=5``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

import pytest

from core.sq_checkpoint import CheckpointEnvelope, entries_to_records, records_to_entries
from core.sq_checkpoint_codec import decode_checkpoint, encode_checkpoint
from core.sq_transition import EventKind, PairHealthRecord, TransitionEvent, transition
from core.sq_types import ConfigSnapshot, HealthState, Outcome, OutcomeSample, PairKey

PAIR = PairKey("model", "transport")
CONFIG = ConfigSnapshot(True, 5, 300.0, 60.0)


def test_restart_incident_waits_for_failure_threshold_not_four_samples() -> None:
    """version=5503/samples=()/window_incomplete_until_s=0: 4 failures stay LIVE, the 5th quarantines."""
    record = PairHealthRecord(PAIR, version=5503, samples=(), window_incomplete_until_s=0.0)
    for at_s in (10.0, 20.0, 30.0, 40.0):
        record, _ = transition(
            record, TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, outcome=Outcome.FAIL_503), CONFIG,
        )
        assert record.state is HealthState.LIVE, f"must not quarantine before the 5th failure (at_s={at_s})"
    record, _ = transition(
        record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 50.0, outcome=Outcome.FAIL_503), CONFIG,
    )
    assert record.state is HealthState.QUARANTINED


@pytest.mark.parametrize(
    ("kind", "outcome"),
    [
        (EventKind.TRAFFIC_SUCCESS, None),
        (EventKind.TRAFFIC_FAILURE, Outcome.FAIL_503),
        (EventKind.TRAFFIC_FAILURE, Outcome.FAIL_TERMINAL),
    ],
)
def test_idle_gap_at_or_beyond_window_s_opens_incomplete_window(
    kind: EventKind, outcome: Outcome | None,
) -> None:
    """A >= window_s idle gap (no restart) must reopen a window on the first new event."""
    stale_sample = (OutcomeSample(5.0, Outcome.SUCCESS),)
    record = PairHealthRecord(PAIR, version=3, samples=stale_sample, window_incomplete_until_s=0.0)
    record, _ = transition(record, TransitionEvent(kind, 1000.0, outcome=outcome), CONFIG)
    assert record.window_incomplete_until_s == 1300.0


def test_idle_gap_shorter_than_window_s_does_not_reopen() -> None:
    """A still-active pre-event sample must keep the window treated as complete."""
    record = PairHealthRecord(
        PAIR, version=3, samples=(OutcomeSample(950.0, Outcome.SUCCESS),), window_incomplete_until_s=0.0,
    )
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 1000.0, outcome=Outcome.FAIL_503)
    record, _ = transition(record, event, CONFIG)
    assert record.window_incomplete_until_s == 0.0


def test_boundary_close_does_not_reopen_at_the_same_instant() -> None:
    """t == window_incomplete_until_s closes the window; it must not reopen right there."""
    record = PairHealthRecord(PAIR, version=1, window_incomplete_until_s=310.0, samples=())
    record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 310.0), CONFIG)
    assert record.window_incomplete_until_s == 0.0


def test_boundary_close_leaves_the_following_window_untouched() -> None:
    """After closing exactly at 310.0, traffic up to 610.0 must not see a stale reopen."""
    record = PairHealthRecord(PAIR, version=1, window_incomplete_until_s=310.0, samples=())
    record, _ = transition(record, TransitionEvent(EventKind.TRAFFIC_SUCCESS, 310.0), CONFIG)
    record, _ = transition(
        record, TransitionEvent(EventKind.TRAFFIC_FAILURE, 609.999, outcome=Outcome.FAIL_503), CONFIG,
    )
    assert record.window_incomplete_until_s == 0.0


def _checkpoint_payload(schema_label: str) -> bytes:
    """Build a real v1 (no window fields) or v3 (expired samples) checkpoint payload."""
    stale = (OutcomeSample(5.0, Outcome.FAIL_503),) if schema_label == "v3" else ()
    envelope = CheckpointEnvelope(
        "boot", 1, 100.0,
        records_to_entries((PairHealthRecord(PAIR, epoch=1, version=42, samples=stale),)),
        schema_version=1 if schema_label == "v1" else 3,
    )
    payload = encode_checkpoint(envelope, CONFIG)
    if schema_label == "v3":
        return payload
    raw = cast(dict[str, object], json.loads(payload))
    raw["schema_version"] = 1
    entry = cast(list[dict[str, object]], raw["records"])[0]
    for field in ("samples", "window_incomplete_until_s", "recovery_generation", "quarantine_started_at_s"):
        _ = entry.pop(field)
    return json.dumps(raw).encode("utf-8")


@pytest.mark.parametrize("schema_label", ["v1", "v3"])
def test_restored_record_with_expired_samples_opens_window_on_next_traffic(schema_label: str) -> None:
    """A v1/v3-restored record (window_incomplete_until_s defaults to 0.0) reopens on stale history."""
    envelope = decode_checkpoint(_checkpoint_payload(schema_label), CONFIG, 1000.0)
    (record,) = entries_to_records(envelope.records)
    assert record.samples == ()
    assert record.window_incomplete_until_s == 0.0
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 1000.0, outcome=Outcome.FAIL_503)
    record, _ = transition(record, event, CONFIG)
    assert record.window_incomplete_until_s == 1300.0


def test_zero_window_s_never_opens_incomplete_window_and_does_not_raise() -> None:
    """window_s=0.0 must short-circuit cleanly, never dividing or scanning samples."""
    zero_window_config = replace(CONFIG, window_s=0.0)
    record = PairHealthRecord(PAIR, version=1, samples=(), window_incomplete_until_s=0.0)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, 1000.0, outcome=Outcome.FAIL_503)
    record, _ = transition(record, event, zero_window_config)
    assert record.window_incomplete_until_s == 0.0


def test_non_finite_event_time_is_not_treated_as_a_fresh_window() -> None:
    """A non-finite/negative at_s must fall back to the record's own prior value, not open a window."""
    record = PairHealthRecord(PAIR, version=1, samples=(), window_incomplete_until_s=42.0)
    event = TransitionEvent(EventKind.TRAFFIC_FAILURE, float("nan"), outcome=Outcome.FAIL_503)
    record, _ = transition(record, event, CONFIG)
    assert record.window_incomplete_until_s == 42.0
