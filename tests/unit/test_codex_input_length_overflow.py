"""Regression tests for Bug #1: Codex input length overflow -> 413 context_length_exceeded."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from core import codex_zero_canon_policy as pol
from core.context_overflow_wire import (
    OVERFLOW_ERROR_CODE,
    OVERFLOW_ERROR_TYPE,
    OVERFLOW_HTTP_STATUS,
    OVERFLOW_MESSAGE_PREFIX,
)
from core.error_code_v2 import v2_code_for
from core.quarantine_outcome import penalty_filter, refusal_view, terminal_outcome
from core.request_retry_orchestrator import failure_kind
from core.resident_failover import (
    cli_resident_refusal,
    handle_json_resident_error,
    maybe_raise_sse_precommit_refusal,
)
from core.route_attempts import RouteRefusal
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import turn_error_sse as tes
from core.stdio_resident.codex_attestation_wire import ZeroCanonSseHeaderGate
from core.stdio_resident.sse_error_bridge import SseErrorContext, handle_sse_stream_exception

REAL_CODEX_ERROR = "resident_protocol_failed: Input exceeds the maximum length of 1048576 characters."
RAW_CODEX_ERROR = "Input exceeds the maximum length of 1048576 characters."
DUMMY_KEY = "sk-dummy-test-000"
DUMMY_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkdW1teSJ9.dummysignature000"

OVERFLOW_CASES = (
    REAL_CODEX_ERROR,
    RAW_CODEX_ERROR,
    "Request exceeds the maximum length of 200000 tokens.",
    "This model's maximum context length is 200000 tokens.",
    "Prompt is too long: 341000 tokens",
    "exceeds the context window",
    "context_length_exceeded",
    "context_window_exceeded",
    "prompt_too_large",
    "Prompt too large for selected model",
)

NON_OVERFLOW_CASES = (
    ("username exceeds the maximum length of 32 characters", 502, "resident_turn_failed"),
    ("resident_protocol_failed: malformed json", 502, "resident_protocol_failed"),
    ("protocol handshake failed", 502, "resident_protocol_failed"),
    ("ordinary upstream failure", 502, "resident_turn_failed"),
)


@pytest.mark.parametrize("text", OVERFLOW_CASES)
def test_overflow_markers_classify_as_413_in_both_classifiers(text: str) -> None:
    assert tes.classify_turn_error(RuntimeError(text)) == (
        OVERFLOW_HTTP_STATUS,
        OVERFLOW_ERROR_TYPE,
        OVERFLOW_ERROR_CODE,
    )
    classified = pol.classify_error(text)
    assert classified.error_class == OVERFLOW_ERROR_CODE
    assert classified.http_status == OVERFLOW_HTTP_STATUS
    assert classified.scope == "turn"
    assert classified.retryable is False
    assert classified.allow_same_model_failover is False


@pytest.mark.parametrize(("text", "expected_status", "expected_code"), NON_OVERFLOW_CASES)
def test_non_overflow_errors_keep_existing_classification(
    text: str, expected_status: int, expected_code: str
) -> None:
    status, _etype, code = tes.classify_turn_error(RuntimeError(text))
    assert (status, code) == (expected_status, expected_code)
    assert pol.classify_error(text).error_class != OVERFLOW_ERROR_CODE


def test_rate_limit_takes_precedence_over_unknown_and_status_413_maps_to_overflow() -> None:
    assert tes.classify_turn_error(RuntimeError("429 rate limit exceeded"))[0] == 429
    classified = pol.classify_error("request rejected", status_code=413)
    assert classified.error_class == OVERFLOW_ERROR_CODE
    assert classified.http_status == 413
    assert classified.retryable is False
    assert classified.allow_same_model_failover is False


def test_typed_protocol_error_with_overflow_text_reclassifies_to_413() -> None:
    class _StreamErr(RuntimeError):
        def __init__(self, msg: str, code: str, http_status: int = 502) -> None:
            super().__init__(msg)
            self.code = code
            self.http_status = http_status

    err = _StreamErr(RAW_CODEX_ERROR, "resident_protocol_failed", 502)
    assert tes.classify_turn_error(err) == (413, "invalid_request_error", "context_length_exceeded")

    typed = _StreamErr("too big", OVERFLOW_ERROR_CODE, 413)
    assert tes.classify_turn_error(typed) == (413, "invalid_request_error", "context_length_exceeded")


def test_build_turn_error_emits_canonical_overflow_wire_and_redacts_secrets() -> None:
    resp = tes.build_turn_error(
        RuntimeError(f"{REAL_CODEX_ERROR} Bearer {DUMMY_KEY} jwt={DUMMY_JWT}"),
        live_sent=0,
    )
    assert resp.status == 413
    assert resp.error_type == "invalid_request_error"
    assert resp.code == "context_length_exceeded"
    assert resp.headers == {}
    assert resp.message.startswith(OVERFLOW_MESSAGE_PREFIX)
    assert resp.sse.endswith(tes.DONE_FRAME)
    assert DUMMY_KEY not in resp.sse and DUMMY_JWT not in resp.sse
    assert DUMMY_KEY not in resp.message and DUMMY_JWT not in resp.message
    assert v2_code_for(413, resp.code) == "context_length_exceeded"

    mid = tes.build_turn_error(RuntimeError(REAL_CODEX_ERROR), live_sent=17)
    assert mid.status == 200
    assert mid.code == "context_length_exceeded"
    assert mid.error_type == "invalid_request_error"

    capped = tes.build_turn_error(RuntimeError(REAL_CODEX_ERROR), live_sent=0, max_chars=40)
    assert len(capped.message) <= 40


def test_codex_protocol_fsm_emits_context_length_exceeded_without_retry() -> None:
    turn_active = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=3,
        next_request_id=4,
        pending_request_id=3,
        thread_id="thr-1",
        turn_id="trn-1",
    )
    nxt, effects = fsm.transition(
        turn_active,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {"jsonrpc": "2.0", "id": 3, "error": {"code": -32600, "message": RAW_CODEX_ERROR}},
            epoch=3,
        ),
    )
    assert nxt.phase is fsm.ProtocolPhase.FAILED
    assert nxt.error_code == OVERFLOW_ERROR_CODE
    assert effects[0].kind is fsm.EffectKind.EMIT_ERROR
    assert effects[0].payload["code"] == OVERFLOW_ERROR_CODE

    nxt2, effects2 = fsm.transition(
        turn_active,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {
                "jsonrpc": "2.0",
                "method": "error",
                "params": {"threadId": "thr-1", "willRetry": True, "error": {"message": RAW_CODEX_ERROR}},
            },
            epoch=3,
        ),
    )
    assert nxt2.phase is fsm.ProtocolPhase.FAILED
    assert nxt2.error_code == OVERFLOW_ERROR_CODE
    assert effects2[0].kind is fsm.EffectKind.EMIT_ERROR
    assert effects2[0].payload["code"] == OVERFLOW_ERROR_CODE


def test_codex_protocol_fsm_overflow_requires_matching_turn_start_request_id() -> None:
    overflow_err = {"code": -32600, "message": RAW_CODEX_ERROR}

    # Handshake (initialize / thread/start): mismatched id is ignored; matching id fails without overflow code.
    for phase in (fsm.ProtocolPhase.INITIALIZING, fsm.ProtocolPhase.THREAD_STARTING):
        hs = fsm.ProtocolState(phase=phase, epoch=1, next_request_id=2, pending_request_id=1)
        nxt_stale, fx_stale = fsm.transition(
            hs,
            fsm.ProtocolEvent(
                fsm.EventKind.SERVER_FRAME,
                {"jsonrpc": "2.0", "id": 999, "error": overflow_err},
                epoch=1,
            ),
        )
        assert nxt_stale == hs and fx_stale == ()

        nxt_match, fx_match = fsm.transition(
            hs,
            fsm.ProtocolEvent(
                fsm.EventKind.SERVER_FRAME,
                {"jsonrpc": "2.0", "id": 1, "error": overflow_err},
                epoch=1,
            ),
        )
        assert nxt_match.phase is fsm.ProtocolPhase.FAILED
        assert nxt_match.error_code == "resident_protocol_failed"
        assert fx_match[0].kind is fsm.EffectKind.EMIT_ERROR
        assert fx_match[0].payload["code"] == "resident_protocol_failed"

    # Turn active: mismatched id (and null id when pending/interrupt unset) must not classify as overflow.
    turn_active = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=3,
        next_request_id=5,
        pending_request_id=3,
        interrupt_request_id=4,
        thread_id="thr-1",
        turn_id="trn-1",
    )
    nxt_stale_turn, fx_stale_turn = fsm.transition(
        turn_active,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {"jsonrpc": "2.0", "id": 999, "error": overflow_err},
            epoch=3,
        ),
    )
    assert nxt_stale_turn == turn_active and fx_stale_turn == ()

    turn_acked = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=3,
        next_request_id=4,
        pending_request_id=None,
        interrupt_request_id=None,
        thread_id="thr-1",
        turn_id="trn-1",
    )
    nxt_null, fx_null = fsm.transition(
        turn_acked,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {"jsonrpc": "2.0", "id": None, "error": overflow_err},
            epoch=3,
        ),
    )
    assert nxt_null == turn_acked and fx_null == ()

    # Error on interrupt_request_id with overflow text must fail with resident_protocol_failed, never overflow.
    nxt_intr, fx_intr = fsm.transition(
        turn_active,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {"jsonrpc": "2.0", "id": 4, "error": overflow_err},
            epoch=3,
        ),
    )
    assert nxt_intr.phase is fsm.ProtocolPhase.FAILED
    assert nxt_intr.error_code == "resident_protocol_failed"
    assert fx_intr[0].kind is fsm.EffectKind.EMIT_ERROR
    assert fx_intr[0].payload["code"] == "resident_protocol_failed"

    # Bound turn/start error (fid == pending_request_id) with overflow text still yields context_length_exceeded.
    nxt_bound, fx_bound = fsm.transition(
        turn_active,
        fsm.ProtocolEvent(
            fsm.EventKind.SERVER_FRAME,
            {"jsonrpc": "2.0", "id": 3, "error": overflow_err},
            epoch=3,
        ),
    )
    assert nxt_bound.phase is fsm.ProtocolPhase.FAILED
    assert nxt_bound.error_code == OVERFLOW_ERROR_CODE
    assert fx_bound[0].kind is fsm.EffectKind.EMIT_ERROR
    assert fx_bound[0].payload["code"] == OVERFLOW_ERROR_CODE


def test_overflow_is_non_retryable_and_does_not_penalize_or_trip_cb() -> None:
    resp = tes.build_turn_error(RuntimeError(REAL_CODEX_ERROR), live_sent=0)
    exc = tes.ResidentTurnError(resp)

    refusal = cli_resident_refusal(exc)
    assert refusal.status_code == 413
    assert failure_kind(refusal) == "forbidden"

    outcome = terminal_outcome(
        refusal_view(resp.status, resp.headers, resp.error_type),
        model_id="gpt-6.1-sol",
        request_id="req-overflow-1",
        transport="codex",
    )
    assert penalty_filter(outcome) is None

    # SSE error bridge must discard (neutral), never record_failure on circuit breaker.
    lease = SimpleNamespace(failures=[], discards=[])
    lease.record_failure = lambda e: lease.failures.append(e)
    lease.record_discard = lambda r: lease.discards.append(r)
    emitted: list[str] = []
    logs: list[str] = []
    handler = SimpleNamespace(_headers_already_sent=True, _client_write_dead=False, _response_status=0)
    ctx = SseErrorContext(
        handler=handler,
        lease=lease,
        emit=lambda frame: (emitted.append(frame), True)[1],
        stream_error_frame=lambda msg, **kw: json.dumps({"error": msg, **kw}),
        log_fn=logs.append,
    )
    assert handle_sse_stream_exception(RuntimeError(REAL_CODEX_ERROR), 0, ctx) is True
    assert lease.failures == []
    assert lease.discards == [OVERFLOW_ERROR_CODE]
    assert handler._response_status == 413

    # Pre-stream gate must also send 413 and record_discard.
    lease2 = SimpleNamespace(failures=[], discards=[])
    lease2.record_failure = lambda e: lease2.failures.append(e)
    lease2.record_discard = lambda r: lease2.discards.append(r)
    sent: list[tuple[int, Any]] = []
    handler2 = SimpleNamespace(
        _review_profile="Zero-Canon",
        _headers_already_sent=False,
        _client_write_dead=False,
        _response_status=0,
        _send=lambda st, body: sent.append((st, body)),
    )
    gate = ZeroCanonSseHeaderGate.for_request(handler2, {"backend": "codex"})
    assert gate.handle_pre_stream_error(RuntimeError(REAL_CODEX_ERROR), lease2, log_fn=logs.append) is True
    assert sent[0][0] == 413
    assert lease2.failures == []
    assert lease2.discards == [OVERFLOW_ERROR_CODE]

    # Precommit failover helpers must record_discard instead of record_failure.
    lease3 = SimpleNamespace(failures=[], discards=[])
    lease3.record_failure = lambda e: lease3.failures.append(e)
    lease3.record_discard = lambda r: lease3.discards.append(r)
    handler3 = SimpleNamespace(
        _transport_attempt=SimpleNamespace(state=SimpleNamespace(committed=False)),
        _headers_already_sent=False,
        _send=lambda st, body: sent.append((st, body)),
    )
    with pytest.raises(RouteRefusal) as r1:
        handle_json_resident_error(handler3, lease3, exc, logs.append)
    assert r1.value.status_code == 413
    assert lease3.failures == []
    assert lease3.discards == [OVERFLOW_ERROR_CODE]

    lease4 = SimpleNamespace(failures=[], discards=[])
    lease4.record_failure = lambda e: lease4.failures.append(e)
    lease4.record_discard = lambda r: lease4.discards.append(r)
    with pytest.raises(RouteRefusal) as r2:
        maybe_raise_sse_precommit_refusal(handler3, lease4, exc, live_sent=0, log_fn=logs.append)
    assert r2.value.status_code == 413
    assert lease4.failures == []
    assert lease4.discards == [OVERFLOW_ERROR_CODE]
