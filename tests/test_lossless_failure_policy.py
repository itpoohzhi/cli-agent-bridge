"""Unit tests for core.lossless_failure_policy classification (pure; no I/O)."""

from __future__ import annotations

import pytest
from lossless_failure_helpers import (
    LEGACY_ERR,
    REQ_ID,
    classify,
    facts_of,
    out_of,
    proof,
)

from core import lossless_failure_policy as fp
from core.error_taxonomy import classify_upstream_error
from core.lossless_delivery_policy import format_lossless_event

# ---- classify: pre-commit ACK ---------------------------------------------


@pytest.mark.parametrize("reason", sorted(fp.ACK_TIMEOUT_REASONS))
def test_ack_reasons_map_to_upstream_ack_timeout(reason: str) -> None:
    facts = facts_of(reason, seq=3)
    err, wire = classify(
        facts, raw_error=LEGACY_ERR, request_id=REQ_ID, replay_proof=proof(True)
    )
    assert (err.category, err.http_status, err.type) == ("TRANSPORT", 502, "agy_error")
    assert err.code == "upstream_ack_timeout"
    assert err.cancellation_subtype == "timeout"
    assert reason in err.message and "seq=3" in err.message
    assert err.request_id == REQ_ID
    assert err.retry_after is None
    assert wire == {
        "reason": reason,
        "seq": 3,
        "chunks_delivered": 1,
        "had_progress": False,
        "out_bytes": 0,
        "pre_commit": True,
        "phase": "A",
    }
    body = err.error_body()
    assert (
        body["code"] == "upstream_ack_timeout"
        and body["cancellation_subtype"] == "timeout"
    )


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("stdin_write_failed", "upstream_stdin_write_failed"),
        ("stdin_unavailable", "upstream_stdin_unavailable"),
    ],
)
def test_stdin_reasons_map_to_dedicated_codes(reason: str, code: str) -> None:
    err, wire = classify(facts_of(reason), raw_error="broken pipe", request_id=REQ_ID)
    assert (err.category, err.http_status, err.code) == ("TRANSPORT", 502, code)
    assert err.cancellation_subtype is None
    assert reason in err.message and "seq=1" in err.message
    assert wire is not None and wire["reason"] == reason and wire["pre_commit"] is True


def test_message_omits_seq_when_unknown() -> None:
    err, _ = classify(facts_of(seq=None), raw_error="x")
    assert "seq=" not in err.message and "chunk_ack_timeout" in err.message


@pytest.mark.parametrize("reason", ["chunk_ack_timeout", "stdin_write_failed"])
def test_retryable_only_with_allow_retry_true(reason: str) -> None:
    facts = facts_of(reason)
    assert classify(facts)[0].retryable is False
    assert classify(facts, replay_proof=proof(False))[0].retryable is False
    assert classify(facts, replay_proof=proof(True))[0].retryable is True


def test_invalid_request_id_is_dropped() -> None:
    err, _ = classify(facts_of(), request_id="bad id\n")
    assert err.request_id == ""


def test_secrets_in_raw_error_are_redacted() -> None:
    tok = "-".join(("sk", "0123456789abcdef"))
    dummy = "".join(("dummy", "0123456789"))
    kv = "=".join(("api" + "_key", dummy))
    bearer = " ".join(("Bearer", "abcdef123456"))
    raw = f"boom {kv} {tok} {bearer} token: hunter2"
    err, _ = classify(facts_of(), raw_error=raw)
    for leaked in (tok, dummy, "abcdef123456", "hunter2"):
        assert leaked not in err.message
    assert "[REDACTED]" in err.message
    assert "chunk_ack_timeout" in err.message


def test_classify_accepts_positional_context_and_defaults() -> None:
    ctx = fp.FailureClassifyContext(raw_error="x", replay_proof=proof(True))
    err, wire = fp.classify_lossless_failure(facts_of(), ctx)
    assert err.retryable is True and wire is not None
    default_err, _ = fp.classify_lossless_failure(facts_of())
    assert default_err.retryable is False


# ---- classify: terminal / legacy paths -------------------------------------


@pytest.mark.parametrize("overrides", [{"out_bytes": 12}, {"response_started": True}])
def test_post_progress_stays_terminal_with_diagnostics(
    overrides: dict[str, object],
) -> None:
    facts = fp.extract_lossless_failure_facts(out_of(**overrides))
    assert facts is not None
    err, wire = classify(
        facts, raw_error=LEGACY_ERR, request_id=REQ_ID, replay_proof=proof(True)
    )
    assert (err.category, err.code, err.retryable) == ("PI_AI_ERROR", 502, False)
    assert wire is not None and wire["pre_commit"] is False


def test_non_a_phase_and_unknown_reason_stay_terminal() -> None:
    for facts in (
        facts_of(phase="B", pre_commit=False),
        facts_of("RuntimeError", pre_commit=False),
    ):
        err, wire = classify(facts, raw_error=LEGACY_ERR, replay_proof=proof(True))
        assert (err.category, err.retryable) == ("PI_AI_ERROR", False)
        assert wire is not None and wire["pre_commit"] is False


def test_no_structured_facts_is_legacy_pi_ai_error() -> None:
    legacy = {"err": LEGACY_ERR, "out_bytes": 0, "response_started": False}
    facts = fp.extract_lossless_failure_facts(legacy)
    err, wire = classify(facts, raw_error=LEGACY_ERR, request_id="req_056b6b78df62b8eb")
    assert (err.category, err.code, err.retryable) == ("PI_AI_ERROR", 502, False)
    assert wire is None


def test_legacy_path_keeps_transport_retry_semantics() -> None:
    err, wire = classify(None, raw_error="connection reset", replay_proof=proof(True))
    assert (err.category, err.retryable, wire) == ("TRANSPORT", True, None)


def test_detail_disabled_kill_switch_is_legacy() -> None:
    err, wire = classify(
        facts_of(), raw_error=LEGACY_ERR, request_id=REQ_ID, detail_enabled=False
    )
    assert (err.category, err.code, err.retryable) == ("PI_AI_ERROR", 502, False)
    assert err.code != "upstream_ack_timeout"
    assert wire is None


@pytest.mark.parametrize("allow_retry", [False, True])
@pytest.mark.parametrize(
    "raw_error", [LEGACY_ERR, "connection reset by peer", "Individual quota reached"]
)
def test_non_precommit_retryable_identical_with_detail_on_and_off(
    raw_error: str, allow_retry: bool
) -> None:
    facts = facts_of(phase="B", pre_commit=False)
    rp = proof(allow_retry)
    direct = classify_upstream_error(raw_error, None, None, "", replay_proof=rp)
    on, _ = classify(facts, raw_error=raw_error, replay_proof=rp, detail_enabled=True)
    off, _ = classify(facts, raw_error=raw_error, replay_proof=rp, detail_enabled=False)
    assert on.retryable == off.retryable == direct.retryable


# ---- telemetry -------------------------------------------------------------


def test_telemetry_fields_and_event_line() -> None:
    facts = facts_of(idle_window_s=30.0, sliding_resets=2, had_progress=True)
    fields = fp.telemetry_fields(facts, req_id=REQ_ID)
    assert fields == {
        "record": "lossless_failure",
        "req_id": REQ_ID,
        "reason": "chunk_ack_timeout",
        "seq": 1,
        "chunks_delivered": 1,
        "had_progress": True,
        "out_bytes": 0,
        "pre_commit": True,
        "phase": "A",
        "sliding_resets": 2,
        "idle_window_s": 30.0,
    }
    line = format_lossless_event("delivery_result", fields)
    assert line.startswith("lossless_event event=delivery_result ")
    for token in (
        "record=lossless_failure",
        f"req_id={REQ_ID}",
        "reason=chunk_ack_timeout",
        "seq=1",
        "pre_commit=True",
        "phase=A",
        "sliding_resets=2",
        "idle_window_s=30.0",
    ):
        assert token in line.split(" ")
    assert "\n" not in line


def test_telemetry_placeholders_for_unknown_values() -> None:
    facts = facts_of(seq=None, phase="", pre_commit=False)
    fields = fp.telemetry_fields(facts, req_id=REQ_ID)
    assert (fields["seq"], fields["phase"], fields["idle_window_s"]) == (
        "none",
        "unknown",
        "none",
    )
    assert "seq=none" in format_lossless_event("delivery_result", fields)


def test_constants_shape() -> None:
    from core.pre_turn_failure_policy import PRE_TURN_STARTUP_REASON

    assert fp.PRECOMMIT_FAILURE_REASONS == fp.ACK_TIMEOUT_REASONS | set(
        fp.STDIN_FAILURE_CODES
    ) | {PRE_TURN_STARTUP_REASON}
    assert fp.ACK_TIMEOUT_REASONS == {
        "chunk_ack_timeout",
        "ack_phase_timeout",
        "chunk_ack_eof",
        "ack_reader_stuck",
    }
