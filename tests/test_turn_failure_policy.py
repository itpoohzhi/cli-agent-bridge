"""L1 unit tests for `core.turn_error_outcome.classify_turn_failure` policy."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.turn_error_outcome import (  # noqa: E402
    FLAG_EARLY_STOP_ISOLATION,
    NEUTRAL_FORMAT_ERROR_KINDS,
    TurnErrorClass,
    classify_turn_failure,
    is_early_stop_isolation_enabled,
)


def test_early_stop_flag_default_and_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill-switch defaults to False and accepts only explicit truthy values."""
    assert is_early_stop_isolation_enabled({}) is False
    for raw in ("1", "true", "TRUE", "yes", "on", "  True  "):
        assert is_early_stop_isolation_enabled({FLAG_EARLY_STOP_ISOLATION: raw}) is True
    for raw in ("", "0", "false", "no", "off", "enabled"):
        assert is_early_stop_isolation_enabled({FLAG_EARLY_STOP_ISOLATION: raw}) is False

    monkeypatch.delenv(FLAG_EARLY_STOP_ISOLATION, raising=False)
    assert is_early_stop_isolation_enabled() is False
    monkeypatch.setenv(FLAG_EARLY_STOP_ISOLATION, "1")
    assert is_early_stop_isolation_enabled() is True


@pytest.mark.parametrize("kind", sorted(NEUTRAL_FORMAT_ERROR_KINDS))
def test_kill_switch_off_keeps_neutral_format_discard(kind: str) -> None:
    """Neutral format errors remain FORMAT_DISCARD with zero penalties when flag is off."""
    decision = classify_turn_failure(kind, isolate_early_stop=False)
    assert decision.error_class is TurnErrorClass.FORMAT_DISCARD
    assert decision.penalize_model is False
    assert decision.record_failure is False
    assert decision.reason == kind


@pytest.mark.parametrize("state", ["ok", "completed", "  OK  "])
def test_kill_switch_off_keeps_ok_turn(state: str) -> None:
    """Clean ok/completed turns stay OK when kill-switch is off."""
    decision = classify_turn_failure(None, state=state, http_status=200, isolate_early_stop=False)
    assert decision.error_class is TurnErrorClass.OK
    assert decision.penalize_model is False
    assert decision.record_failure is False
    assert decision.reason == "ok"


@pytest.mark.parametrize(
    ("error_kind", "http_status", "error_text", "expected_reason"),
    [
        ("context_length_exceeded", None, None, "context_length_exceeded"),
        (None, 413, None, "http_413"),
        ("native_tool_early_stop", None, None, "native_tool_early_stop"),
        ("", None, "native_tool_early_stop", "native_tool_early_stop"),
        ("rate_limit", 429, None, "rate_limit"),
        ("quota_exceeded", None, None, "quota_exceeded"),
    ],
)
def test_kill_switch_off_penalizes_non_neutral_errors(
    error_kind: str | None,
    http_status: int | None,
    error_text: str | None,
    expected_reason: str,
) -> None:
    """With isolate_early_stop=False, context overflow and early stop remain INFRA_PROCESS."""
    decision = classify_turn_failure(
        error_kind,
        http_status=http_status,
        error_text=error_text,
        isolate_early_stop=False,
    )
    assert decision.error_class is TurnErrorClass.INFRA_PROCESS
    assert decision.penalize_model is True
    assert decision.record_failure is True
    assert decision.reason == expected_reason


@pytest.mark.parametrize(
    ("error_kind", "error_text"),
    [
        ("native_tool_early_stop", None),
        ("native_tool_early_stop", "any detail"),
        ("", "native_tool_early_stop"),
        (None, "  native_tool_early_stop  "),
    ],
)
def test_isolate_early_stop_matches_exact_kind_or_empty_kind_text(
    error_kind: str | None, error_text: str | None
) -> None:
    """Early stop isolates only for exact error_kind or empty error_kind + exact error_text."""
    decision = classify_turn_failure(
        error_kind,
        error_text=error_text,
        isolate_early_stop=True,
    )
    assert decision.error_class is TurnErrorClass.MODEL_BEHAVIOR_EARLY_STOP
    assert decision.penalize_model is False
    assert decision.record_failure is False
    assert decision.reason == "native_tool_early_stop"


@pytest.mark.parametrize(
    ("error_kind", "http_status", "error_text", "expected_reason"),
    [
        ("rate_limit", 429, "native_tool_early_stop", "rate_limit"),
        ("quota_exceeded", None, "native_tool_early_stop", "quota_exceeded"),
        ("", 429, "native_tool_early_stop", "http_429"),
        ("native_tool_early_stop", 429, "native_tool_early_stop", "http_429"),
    ],
)
def test_quota_and_429_precede_early_stop_when_flag_enabled(
    error_kind: str | None,
    http_status: int | None,
    error_text: str | None,
    expected_reason: str,
) -> None:
    """Explicit quota_exceeded / rate_limit / HTTP 429 always penalize as INFRA_QUOTA."""
    decision = classify_turn_failure(
        error_kind,
        http_status=http_status,
        error_text=error_text,
        isolate_early_stop=True,
    )
    assert decision.error_class is TurnErrorClass.INFRA_QUOTA
    assert decision.penalize_model is True
    assert decision.record_failure is True
    assert decision.reason == expected_reason


@pytest.mark.parametrize("error_kind", ["infra_error", "timeout", "process_crash"])
def test_explicit_non_early_stop_kind_not_shadowed_by_error_text(error_kind: str) -> None:
    """Explicit error_kind like infra_error/timeout is never shadowed by free-form error_text."""
    decision = classify_turn_failure(
        error_kind,
        error_text="native_tool_early_stop",
        isolate_early_stop=True,
    )
    assert decision.error_class is TurnErrorClass.INFRA_PROCESS
    assert decision.penalize_model is True
    assert decision.record_failure is True
    assert decision.reason == error_kind


def test_isolate_early_stop_classifies_format_and_client_capacity() -> None:
    """Format errors and context_length_exceeded / HTTP 413 map cleanly without model penalties."""
    fmt = classify_turn_failure(
        "malformed_tool_call", error_text="native_tool_early_stop", isolate_early_stop=True
    )
    assert fmt.error_class is TurnErrorClass.FORMAT_DISCARD
    assert fmt.penalize_model is False
    assert fmt.record_failure is False
    assert fmt.reason == "malformed_tool_call"

    cap_kind = classify_turn_failure("context_length_exceeded", isolate_early_stop=True)
    assert cap_kind.error_class is TurnErrorClass.CLIENT_CAPACITY
    assert cap_kind.penalize_model is False
    assert cap_kind.record_failure is False
    assert cap_kind.reason == "context_length_exceeded"

    cap_413 = classify_turn_failure(
        "", http_status=413, error_text="native_tool_early_stop", isolate_early_stop=True
    )
    assert cap_413.error_class is TurnErrorClass.CLIENT_CAPACITY
    assert cap_413.penalize_model is False
    assert cap_413.record_failure is False
    assert cap_413.reason == "http_413"


def test_ok_fallback_and_frozen_decision_invariants() -> None:
    """Verify OK checks, bool http_status rejection, unknown fallback, and immutability."""
    ok_decision = classify_turn_failure(None, state="ok", http_status=200, isolate_early_stop=True)
    assert ok_decision.error_class is TurnErrorClass.OK
    assert ok_decision.penalize_model is False
    assert ok_decision.record_failure is False

    bool_status: Any = True
    ok_bool = classify_turn_failure(None, state="ok", http_status=bool_status, isolate_early_stop=True)
    assert ok_bool.error_class is TurnErrorClass.OK

    bad_status = classify_turn_failure(None, state="ok", http_status=500, isolate_early_stop=True)
    assert bad_status.error_class is TurnErrorClass.INFRA_PROCESS
    assert bad_status.penalize_model is True
    assert bad_status.reason == "http_500"

    unknown = classify_turn_failure(None, isolate_early_stop=True)
    assert unknown.error_class is TurnErrorClass.INFRA_PROCESS
    assert unknown.penalize_model is True
    assert unknown.record_failure is True
    assert unknown.reason == "infra_process"

    with pytest.raises(FrozenInstanceError):
        setattr(unknown, "penalize_model", False)
