from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.codex_zero_canon_policy import classify_error  # noqa: E402
from core.log_redaction import redact_log_text  # noqa: E402
from core.stdio_resident.codex_protocol_fsm import (  # noqa: E402
    EffectKind,
    EventKind,
    ProtocolEffect,
    ProtocolEvent,
    ProtocolPhase,
    ProtocolState,
    transition,
)
from core.stdio_resident.codex_usage import format_codex_effect_error  # noqa: E402
from core.stdio_resident.turn_error_sse import DONE_FRAME, build_turn_error  # noqa: E402

THREAD = "thread-ac01"
TURN = "turn-ac01"
OBJ429 = {"httpConnectionFailed": {"httpStatusCode": 429}}
OBJ503 = {"httpConnectionFailed": {"httpStatusCode": 503}}
RETRY_DETAILS = '{"retry_after": 12}'


@pytest.fixture(autouse=True)
def _fast_fail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", "1")
    monkeypatch.setenv("BRIDGE_QUOTA_COOLDOWN_MAX_S", "604800")
    monkeypatch.delenv("BRIDGE_RESIDENT_RETRY_AFTER_MAX_S", raising=False)


def _active_state() -> ProtocolState:
    return ProtocolState(phase=ProtocolPhase.TURN_ACTIVE, thread_id=THREAD, turn_id=TURN)


def _event(method: str, params: dict[str, object]) -> ProtocolEvent:
    return ProtocolEvent(EventKind.SERVER_FRAME, {"jsonrpc": "2.0", "method": method, "params": params})


def _params(info: object, message: str, *, retry: bool = True, details: object = None) -> dict[str, object]:
    error: dict[str, object] = {"message": message, "codexErrorInfo": info}
    if details is not None:
        error["additionalDetails"] = details
    return {"threadId": THREAD, "turnId": TURN, "willRetry": retry, "error": error}


def _failure_effect(params: dict[str, object]) -> tuple[ProtocolState, ProtocolEffect]:
    next_state, effects = transition(_active_state(), _event("error", params))
    assert next_state.phase is ProtocolPhase.FAILED
    effect = next(effect for effect in effects if effect.kind is EffectKind.EMIT_ERROR)
    return next_state, effect


def _failure_text(params: dict[str, object]) -> str:
    _, effect = _failure_effect(params)
    return format_codex_effect_error(effect.payload)


@pytest.mark.parametrize(
    ("info", "message", "details", "quota", "code"),
    [
        ("rateLimitExceeded", "Too many requests", None, 0, "rate_limit_transient"),
        ("usageLimitExceeded", "Usage limit reached", None, 1, "quota_exhausted"),
        ("sessionBudgetExceeded", "Session budget exhausted", None, 1, "quota_exhausted"),
        (OBJ429, "Too many requests", None, 0, "rate_limit_transient"),
        (OBJ429, "Too many requests", '{"error":"insufficient_quota"}', 1, "quota_exhausted"),
        (OBJ429, "Too many requests", RETRY_DETAILS, 0, "rate_limit_transient"),
        (OBJ429, "Too many requests [reshttp status=503]", None, 0, "rate_limit_transient"),
        ({"responseStreamConnectionFailed": {"httpStatusCode": 429}}, "Stream 429", None, 0, "rate_limit_transient"),
        ({"responseStreamDisconnected": {"httpStatusCode": 429}}, "Disconnected 429", None, 0, "rate_limit_transient"),
        ({"responseTooManyFailedAttempts": {"httpStatusCode": 429}}, "Attempts 429", None, 0, "rate_limit_transient"),
    ],
)
def test_ac01_ac03_wire_fast_fail_and_http_429(
    info: object, message: str, details: object, quota: int, code: str
) -> None:
    text = _failure_text(_params(info, message, details=details))
    assert "[res429 info=" in text and f"q={quota}" in text and "ev=wire]" in text
    assert "[reshttp" not in text
    response = build_turn_error(RuntimeError(text))
    assert (response.status, response.code) == (429, code)
    assert classify_error(text.lower(), status_code=429).error_class == code
    assert response.headers == ({"Retry-After": "12"} if details == RETRY_DETAILS else {})


def test_ac01_will_retry_false_and_turn_completed_failed() -> None:
    text = _failure_text(_params("rateLimitExceeded", "Too many requests", retry=False))
    assert "[res429" in text and "[reshttp" not in text
    params: dict[str, object] = {
        "threadId": THREAD,
        "turn": {
            "id": TURN,
            "status": "failed",
            "error": {"message": "Usage limit reached", "codexErrorInfo": "usageLimitExceeded"},
        },
    }
    next_state, effects = transition(_active_state(), _event("turn/completed", params))
    assert next_state.phase is ProtocolPhase.FAILED
    effect = next(effect for effect in effects if effect.kind is EffectKind.EMIT_ERROR)
    completed_text = format_codex_effect_error(effect.payload)
    assert "q=1" in completed_text and "ev=wire" in completed_text
    assert build_turn_error(RuntimeError(completed_text)).code == "quota_exhausted"


@pytest.mark.parametrize(
    "params",
    [
        _params("internalServerError", "Internal server error"),
        _params("serverOverloaded", "Server overloaded"),
        _params(OBJ503, "Service unavailable"),
        {"threadId": THREAD, "turnId": TURN, "willRetry": True, "error": None},
    ],
)
def test_ac02_non_rate_limit_will_retry_is_as_is(params: dict[str, object]) -> None:
    state = _active_state()
    assert transition(state, _event("error", params)) == (state, ())


def test_ac02_foreign_thread_is_ignored_even_for_429() -> None:
    state = _active_state()
    params = _params("rateLimitExceeded", "Too many requests")
    params["threadId"] = "another-thread"
    assert transition(state, _event("error", params)) == (state, ())


@pytest.mark.parametrize(
    ("prefix", "marker", "code"),
    [
        ("resident_protocol_failed", "info=usage_limit_exceeded http=429 q=1 retry_after=12", "quota_exhausted"),
        ("turn_failed", "info=rate_limit_exceeded http=429 q=0 retry_after=12", "rate_limit_transient"),
    ],
)
def test_ac03_turn_error_prefixes_and_retry_after(prefix: str, marker: str, code: str) -> None:
    error = RuntimeError(f"{prefix}: failed [res429 {marker} ev=wire]")
    response = build_turn_error(error)
    assert (response.status, response.code) == (429, code)
    assert response.headers == {"Retry-After": "12"}
    assert classify_error("generic failure", status_code=429).http_status == 429
    assert classify_error("usagelimitexceeded", status_code=None).error_class == "quota_exhausted"


def test_ac03_log_redaction_removes_secrets() -> None:
    secret = "sk-live-ac03-secret-value-1234567890"
    redacted = redact_log_text(f"request failed with Authorization=Bearer {secret}")
    assert secret not in redacted


def test_ac05_kill_switch_preserves_retry_and_disables_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BRIDGE_RESIDENT_429_FAST_FAIL_ENABLED", "0")
    state = _active_state()
    params = _params("rateLimitExceeded", "Too many requests")
    assert transition(state, _event("error", params)) == (state, ())
    text = _failure_text(_params("rateLimitExceeded", "Too many requests", retry=False))
    assert "[res429" not in text and "[reshttp" not in text


def test_ac09_overload_text_fallback_and_explicit_503() -> None:
    text = _failure_text(_params("serverOverloaded", "Server overloaded with HTTP 429"))
    assert "[res429" in text and "ev=text]" in text
    assert build_turn_error(RuntimeError(text)).status == 429
    state = _active_state()
    ignored = _params(OBJ503, "Service unavailable, not 429")
    assert transition(state, _event("error", ignored)) == (state, ())
    failed = _failure_text(_params(OBJ503, "Service unavailable, fake 429", retry=False))
    assert "[reshttp status=503]" in failed and "[res429" not in failed
    response = build_turn_error(RuntimeError(failed))
    assert response.status == 502 and response.status != 429


def test_ac08_post_byte_turn_error_is_sse_200() -> None:
    marker = "[res429 info=rate_limit_exceeded http=429 q=0 retry_after=12 ev=wire]"
    response = build_turn_error(RuntimeError(f"resident_protocol_failed: failed {marker}"), live_sent=1)
    assert response.status == 200 and response.headers == {}
    assert "data:" in response.sse and "error" in response.sse
    assert response.sse.endswith(DONE_FRAME)
