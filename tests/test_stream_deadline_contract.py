"""RED tests for REQ-AGY-002 stream deadline & admission contract."""

from __future__ import annotations

import importlib
from typing import Any

import pytest

DEFAULT_TOTAL_S = 1020.0
DEFAULT_RESERVE_S = 5.5
DEFAULT_BACKOFF_CAP_S = 8.0
DEFAULT_REQUESTED_ATTEMPTS = 3


def _load_contract() -> Any:
    return importlib.import_module("core.stream_deadline_contract")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("840", 840.0),
        (" 12.5 ", 12.5),
    ],
)
def test_parse_seconds_valid(raw: str, expected: float) -> None:
    contract = _load_contract()
    assert contract.parse_seconds(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["0", "-1", "inf", "nan", "abc", None],
)
def test_parse_seconds_invalid(raw: str | None) -> None:
    contract = _load_contract()
    assert contract.parse_seconds(raw) is None


def test_resolve_deadlines_header_overrides_config() -> None:
    contract = _load_contract()
    inputs = contract.DeadlineInputs(
        header_first_event_s=840.0,
        header_idle_s=300.0,
        header_safety_cap_s=3600.0,
        config_first_event_s=120.0,
        config_idle_s=180.0,
        config_safety_cap_s=1800.0,
    )
    resolved = contract.resolve_deadlines(inputs)
    assert resolved.first_event_s == 840.0
    assert resolved.idle_s == 300.0
    assert resolved.safety_cap_s == 3600.0


def test_resolve_deadlines_falls_back_to_config() -> None:
    contract = _load_contract()
    inputs = contract.DeadlineInputs(
        header_first_event_s=None,
        header_idle_s=None,
        header_safety_cap_s=None,
        config_first_event_s=120.0,
        config_idle_s=240.0,
        config_safety_cap_s=1800.0,
    )
    resolved = contract.resolve_deadlines(inputs)
    assert resolved.first_event_s == 120.0
    assert resolved.idle_s == 240.0
    assert resolved.safety_cap_s == 1800.0


def test_resolve_deadlines_clamps_to_safety_cap() -> None:
    contract = _load_contract()
    inputs = contract.DeadlineInputs(
        header_first_event_s=1500.0,
        header_idle_s=1200.0,
        header_safety_cap_s=900.0,
        config_first_event_s=120.0,
        config_idle_s=300.0,
        config_safety_cap_s=3600.0,
    )
    resolved = contract.resolve_deadlines(inputs)
    assert resolved.safety_cap_s == 900.0
    assert resolved.first_event_s <= resolved.safety_cap_s
    assert resolved.idle_s <= resolved.safety_cap_s
    assert resolved.first_event_s == 900.0
    assert resolved.idle_s == 900.0


def test_admit_attempts_first_120_keeps_three_attempts() -> None:
    contract = _load_contract()
    req = contract.AdmissionInput(
        DEFAULT_TOTAL_S,
        DEFAULT_RESERVE_S,
        DEFAULT_BACKOFF_CAP_S,
        DEFAULT_REQUESTED_ATTEMPTS,
        120.0,
    )
    res = contract.admit_attempts(req)
    assert res.admitted == 3
    assert round(res.attempt_budget_s, 3) == 332.833
    assert res.effective_first == 120.0


def test_admit_attempts_first_840_reduces_to_one_attempt() -> None:
    contract = _load_contract()
    req = contract.AdmissionInput(
        DEFAULT_TOTAL_S,
        DEFAULT_RESERVE_S,
        DEFAULT_BACKOFF_CAP_S,
        DEFAULT_REQUESTED_ATTEMPTS,
        840.0,
    )
    res = contract.admit_attempts(req)
    assert res.admitted == 1
    assert res.attempt_budget_s == pytest.approx(1014.5, abs=1e-6)
    assert res.effective_first == 840.0
    assert res.reason == "attempts_reduced"


def test_admit_attempts_first_2000_clamps_to_usable_total() -> None:
    contract = _load_contract()
    req = contract.AdmissionInput(
        DEFAULT_TOTAL_S,
        DEFAULT_RESERVE_S,
        DEFAULT_BACKOFF_CAP_S,
        DEFAULT_REQUESTED_ATTEMPTS,
        2000.0,
    )
    res = contract.admit_attempts(req)
    assert res.admitted == 1
    assert res.effective_first == pytest.approx(1014.5, abs=1e-6)
    assert res.reason == "first_event_exceeds_total"


def test_admit_attempts_pre_output_budget_235() -> None:
    contract = _load_contract()
    req = contract.AdmissionInput(
        DEFAULT_TOTAL_S,
        DEFAULT_RESERVE_S,
        DEFAULT_BACKOFF_CAP_S,
        DEFAULT_REQUESTED_ATTEMPTS,
        840.0,
        pre_output_budget_s=235.0,
    )
    res = contract.admit_attempts(req)
    total_attempts_and_pauses = (
        res.admitted * res.attempt_budget_s
        + (res.admitted - 1) * DEFAULT_BACKOFF_CAP_S
    )
    assert res.admitted == 1
    assert res.effective_first == pytest.approx(235.0, abs=1e-6)
    assert total_attempts_and_pauses <= 235.0


@pytest.mark.parametrize(
    ("reason", "has_progress", "expected"),
    [
        ("IDLE", False, "first_event_timeout"),
        ("IDLE", True, "idle_timeout"),
        ("CAP_EXPIRED", False, "safety_cap"),
        ("CAP_EXPIRED", True, "safety_cap"),
    ],
)
def test_timeout_phase_for_mapping(
    reason: str,
    has_progress: bool,
    expected: str,
) -> None:
    contract = _load_contract()
    assert contract.timeout_phase_for(reason, has_progress=has_progress) == expected


def test_remaining_deadline_contract_edge_cases():
    contract = _load_contract()
    for bad in (
        True,
        False,
        None,
        "",
        "   ",
        "abc",
        object(),
        float("inf"),
        float("-inf"),
        -1,
        0,
    ):
        assert contract.parse_seconds(bad) is None
    assert contract.parse_seconds(" 2.5 ") == 2.5

    with pytest.raises(ValueError, match="x must be a positive finite number"):
        contract._require_positive("x", "bad")

    assert contract.timeout_phase_for("first_event", has_progress=True) == "first_event_timeout"
    assert contract.timeout_phase_for("first_event_timeout", has_progress=True) == "first_event_timeout"
    assert contract.timeout_phase_for("idle_timeout", has_progress=False) == "idle_timeout"
