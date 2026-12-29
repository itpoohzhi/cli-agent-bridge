"""Regression coverage for the Hermes high-speed resident failure modes."""

from __future__ import annotations

from collections.abc import Mapping

from adapters.stdio_drivers.agy_launch_contract import build_agy_argv_spec
from core.agy_native_tools_slip_policy import (
    SlipInput,
    evaluate_native_tools_slip,
)
from core.agy_turn_policy import (
    RESIDENT_CHUNKING_HARD_DISABLED,
    resolve_turn_policy,
)
from core.stdio_resident.frame_admission import admit_resident_frame
from core.stdio_resident.resident_accel_policy import (
    ResidentAccelPolicy,
    resolve_resident_accel_policy,
)
from core.turn_outcome_contract import TurnOutcome, format_turn_done_fields

OPEN_TAG = chr(60) + "tool_call>"
CLOSE_TAG = chr(60) + "/tool_call>"
AUTO_DENIED_MARKER = "jetski: no output produced"
CHUNKING_KEY = "AGY_RESIDENT_CHUNKING_ENABLED"
COMPACT_MODE_KEY = "BRIDGE_COMPACT_TOOL_SCHEMA_MODE"
DIGEST_CLEANUP_KEY = "BRIDGE_COMPACT_DIGEST_CLEANUP_ENABLED"
FRAME_THRESHOLD_BYTES = 98304


def _bool_resolver(
    key: str,
    env: Mapping[str, str],
    snapshot: Mapping[str, object] | None,
) -> tuple[bool, str]:
    if key == CHUNKING_KEY:
        return True, "env"
    return False, "default"


def _auto_denied_input(
    *,
    retry_attempt: int = 0,
    stream_committed: bool = False,
) -> SlipInput:
    return SlipInput(
        emulate_tools=True,
        has_attachments=False,
        zero_canon=False,
        state="error",
        rc=1,
        text="",
        tool_calls_count=0,
        tool_events=0,
        err=AUTO_DENIED_MARKER,
        stderr_tail="",
        stream_committed=stream_committed,
        retry_attempt=retry_attempt,
    )


def test_truncated_tool_call_is_reported_as_malformed() -> None:
    outcome = TurnOutcome(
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

    fields = format_turn_done_fields(outcome)

    assert fields["outcome_kind"] == "malformed"
    assert OPEN_TAG not in str(fields["redacted_tail"])


def test_chunking_env_cannot_bypass_hard_guard() -> None:
    policy = resolve_turn_policy(
        {},
        {CHUNKING_KEY: "1"},
        bool_resolver=_bool_resolver,
        generation=0,
        corrupt=False,
    )

    assert RESIDENT_CHUNKING_HARD_DISABLED is True
    assert dict(policy.sources)[CHUNKING_KEY] == "hard_guard_off"


def test_auto_denied_slip_retries_with_fresh_cid() -> None:
    verdict = evaluate_native_tools_slip(
        _auto_denied_input(), enabled=True, max_retries=1
    )

    assert verdict.slipped is True
    assert verdict.action == "retry_fresh_cid"


def test_auto_denied_slip_fails_closed_after_retry() -> None:
    verdict = evaluate_native_tools_slip(
        _auto_denied_input(retry_attempt=1), enabled=True, max_retries=1
    )

    assert verdict.slipped is True
    assert verdict.action == "fail_closed_error"


def test_committed_stream_is_never_retried() -> None:
    verdict = evaluate_native_tools_slip(
        _auto_denied_input(stream_committed=True), enabled=True
    )

    assert verdict.action != "retry_fresh_cid"


def test_disabled_slip_policy_takes_no_action() -> None:
    verdict = evaluate_native_tools_slip(_auto_denied_input(), enabled=False)

    assert verdict.action == "none"


def test_frame_admission_defaults_match_explicit_values() -> None:
    frame = (OPEN_TAG + "{}" + CLOSE_TAG).encode("utf-8")

    implicit = admit_resident_frame(frame)
    explicit = admit_resident_frame(
        frame,
        threshold_bytes=FRAME_THRESHOLD_BYTES,
        enabled=False,
        already_handed_off=False,
    )

    assert implicit == explicit


def test_enabled_frame_admission_distinguishes_oversized_frame() -> None:
    small = admit_resident_frame(b"x", enabled=True)
    oversized = admit_resident_frame(
        b"x" * (FRAME_THRESHOLD_BYTES + 1), enabled=True
    )

    assert small != oversized


def test_compact_tool_schema_mode_is_a_policy_field() -> None:
    policy = ResidentAccelPolicy(compact_tool_schema_mode="balanced")

    assert policy.compact_tool_schema_mode == "balanced"


def test_compact_digest_cleanup_flag_prevents_churn() -> None:
    balanced = resolve_resident_accel_policy(
        {COMPACT_MODE_KEY: "balanced", DIGEST_CLEANUP_KEY: True}, {}
    )
    off = resolve_resident_accel_policy(
        {COMPACT_MODE_KEY: "off", DIGEST_CLEANUP_KEY: True}, {}
    )

    assert balanced.compact_tool_schema_mode == "off"
    assert off.compact_tool_schema_mode == "off"
    assert balanced.policy_digest() == off.policy_digest()


def test_launch_spec_carries_model_and_print_timeout() -> None:
    base_argv = ["agy"]
    options = {
        "model": "test-model",
        "emulate_isolation_enabled": True,
        "emulate_tools": True,
        "has_attachments": False,
    }

    spec = build_agy_argv_spec(base_argv, options, print_timeout="30s")
    rendered = repr(spec)

    assert "test-model" in rendered
    assert "30s" in rendered
    assert base_argv == ["agy"]
