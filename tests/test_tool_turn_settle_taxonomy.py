"""Юнит-тесты политики завершения tool-turn, HTTP 502 таксономии и delivery FSM."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

from core import tool_call_schema_policy
from core.tool_turn_settle_policy import (
    ToolTurnSettleConfig,
    ToolTurnSettleState,
    decide_session_commit,
    evaluate_tool_turn_settle,
    evaluate_tool_turn_settle_fail_closed,
)
from core.tool_turn_taxonomy import (
    ToolTurnErrorKind,
    build_tool_turn_error_body,
    classify_tool_turn_error,
    classify_tool_turn_taxonomy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FSM_REL_PATH = "bridges/agy-bridge/agy_runtime/stream_delivery_fsm.py"
FSM_MODULE_NAME = "_test_agy_stream_delivery_fsm"


def _load_stream_delivery_fsm() -> Any:
    """Динамически загружает модуль stream_delivery_fsm из bridges/agy-bridge."""
    if FSM_MODULE_NAME in sys.modules:
        return sys.modules[FSM_MODULE_NAME]
    path = REPO_ROOT / FSM_REL_PATH
    spec = importlib.util.spec_from_file_location(FSM_MODULE_NAME, path)
    assert spec is not None and spec.loader is not None, f"Cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[FSM_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _open_state(
    *,
    now: float = 100.0,
    has_calls: bool = False,
    proc_exited: bool = False,
    last_open_ts: float = 99.0,
) -> ToolTurnSettleState:
    """Создаёт состояние открытого tool_call для проверок settle-политики."""
    return ToolTurnSettleState(
        now=now,
        has_error=False,
        has_open_tool_call=True,
        has_calls=has_calls,
        last_open_chunk_ts=last_open_ts,
        last_chunk_ts=last_open_ts,
        calls_closed_ts=90.0 if has_calls else 0.0,
        proc_exited=proc_exited,
    )


def test_settle_proc_exited_with_open_tool_call_fails_closed() -> None:
    """Выход процесса при открытом tool_call всегда возвращает truncated_tool_call."""
    cfg = ToolTurnSettleConfig()
    decisions = (
        evaluate_tool_turn_settle(_open_state(proc_exited=True), cfg),
        evaluate_tool_turn_settle_fail_closed(
            _open_state(has_calls=True, proc_exited=True), cfg
        ),
    )
    for dec in decisions:
        assert (dec.action, dec.error_kind) == ("stall_error", "truncated_tool_call")
        assert dec.should_stop and dec.tool_turn_stop and not dec.dispatch_allowed


def test_settle_stalled_open_call_fail_closed_vs_legacy() -> None:
    """Зависший открытый tool_call различает режимы fail-closed и legacy."""
    state = _open_state(now=130.0, has_calls=True, last_open_ts=100.0)
    cfg = ToolTurnSettleConfig(stall_timeout_s=30.0, fail_closed_open_call=False)

    fc = evaluate_tool_turn_settle_fail_closed(state, cfg)
    assert (fc.action, fc.error_kind) == ("stall_error", "stalled_tool_call")
    assert fc.should_stop and fc.tool_turn_stop and not fc.dispatch_allowed
    assert fc.error_message

    legacy = evaluate_tool_turn_settle(state, cfg)
    assert (legacy.action, legacy.error_kind) == ("forced_stop", "")
    assert legacy.should_stop and legacy.tool_turn_stop and legacy.dispatch_allowed


def test_settle_continue_and_idempotency() -> None:
    """Повторные вызовы с тем же состоянием идемпотентны и продолжают активный стрим."""
    state = _open_state(now=105.0, last_open_ts=100.0)
    cfg = ToolTurnSettleConfig(stall_timeout_s=30.0)
    first = evaluate_tool_turn_settle(state, cfg)
    assert first == evaluate_tool_turn_settle(state, cfg)
    assert first.action == "continue" and not first.should_stop
    assert (
        evaluate_tool_turn_settle_fail_closed(state, cfg)
        == evaluate_tool_turn_settle_fail_closed(state, cfg)
    )


@pytest.mark.parametrize(
    ("state", "rc", "tool_turn_stop", "expected"),
    [
        ("done", 0, False, "commit"),
        ("done", 0, True, "invalidate"),
        ("done", 1, False, "invalidate"),
        ("done", None, False, "invalidate"),
        ("error", 0, False, "invalidate"),
        ("running", 0, False, "invalidate"),
    ],
)
def test_decide_session_commit_clean_vs_invalidate(
    state: str, rc: int | None, tool_turn_stop: bool, expected: str
) -> None:
    """Фиксация сессии разрешена только при чистом done, rc=0 и без tool_turn_stop."""
    decision = decide_session_commit(
        state=state,
        rc=rc,
        tool_turn_stop=tool_turn_stop,
        conversation_id="cid-valid-1",
        cid_valid=True,
    )
    assert decision == expected


@pytest.mark.parametrize(
    ("cid", "valid"), [("", True), ("cid-bad", False), ("", False)]
)
def test_decide_session_commit_rejects_invalid_or_empty_cid(
    cid: str, valid: bool
) -> None:
    """Невалидный или пустой conversation_id никогда не приводит к commit."""
    decision = decide_session_commit(
        state="done", rc=0, tool_turn_stop=False, conversation_id=cid, cid_valid=valid
    )
    assert decision in ("noop", "invalidate")


@pytest.mark.parametrize(
    ("error_text", "expected_kind"),
    [
        ("tool call stalled: stream timed out", ToolTurnErrorKind.STALLED_TOOL_CALL),
        ("truncated tool call: unexpected EOF", ToolTurnErrorKind.TRUNCATED_TOOL_CALL),
        ("unauthorized tool 'rm_rf': forbidden", ToolTurnErrorKind.UNAUTHORIZED_TOOL),
        ("malformed json: invalid JSON syntax", ToolTurnErrorKind.MALFORMED_JSON),
    ],
)
def test_taxonomy_classifies_four_http_502_classes(
    error_text: str, expected_kind: ToolTurnErrorKind
) -> None:
    """Таксономия строго классифицирует 4 класса ошибок HTTP 502 и сохраняет compat."""
    spec = classify_tool_turn_taxonomy(error_text, provider_label="agy")
    assert (spec.kind, spec.http_code) == (expected_kind, 502)
    if spec.error_class:
        assert spec.error_class == expected_kind.value

    body = build_tool_turn_error_body(error_text, provider_label="agy")
    assert {"message", "type", "code", "detail", "error_class"} <= set(body.keys())
    assert body["code"] == 502
    assert body["error_class"] == expected_kind.value
    assert body["type"] in {expected_kind.value, ToolTurnErrorKind.PARSE_ERROR.value}


def test_classify_tool_turn_error_limit_repetition_and_reexports() -> None:
    """Проверяет классификацию limit/repetition loop и реэкспорт из schema_policy."""
    rep_spec = classify_tool_turn_error("loop detected", is_repetition_loop=True)
    assert rep_spec.kind == ToolTurnErrorKind.REPETITION_LOOP
    assert rep_spec.http_code == 502
    rep_body = build_tool_turn_error_body("loop detected", is_repetition_loop=True)
    assert rep_body["code"] == 502
    assert rep_body["type"] == ToolTurnErrorKind.REPETITION_LOOP.value

    limit_err = tool_call_schema_policy.ToolCallLimitExceededError("calls", 5, 5)
    lim_spec = classify_tool_turn_error("", limit_error=limit_err)
    assert lim_spec.kind == ToolTurnErrorKind.LIMIT_EXCEEDED
    assert lim_spec.http_code == 502
    assert "5" in lim_spec.message
    lim_body = build_tool_turn_error_body("", limit_error=limit_err)
    assert lim_body["code"] == 502
    assert lim_body["type"] == ToolTurnErrorKind.LIMIT_EXCEEDED.value

    assert tool_call_schema_policy.ToolTurnErrorKind is ToolTurnErrorKind
    assert (
        tool_call_schema_policy.classify_tool_turn_taxonomy
        is classify_tool_turn_taxonomy
    )
    assert (
        tool_call_schema_policy.build_tool_turn_error_body is build_tool_turn_error_body
    )


def test_taxonomy_redacts_canary_secrets() -> None:
    """Секретные токены и Bearer-канарейки редактируются в detail и message."""
    secret_sk = "sk-test-secret-token-1234567890abcdef"
    secret_bearer = "top-secret-canary-token-xyz123456"
    error_text = f"malformed json with Authorization: Bearer {secret_bearer} and api_key={secret_sk}"
    spec = classify_tool_turn_taxonomy(error_text, provider_label="agy")
    body = build_tool_turn_error_body(error_text, provider_label="agy")
    detail, message = body["detail"], body["message"]
    assert isinstance(detail, str) and isinstance(message, str)
    for text in (spec.detail, spec.message, detail, message):
        assert secret_sk not in text and secret_bearer not in text
    custom = classify_tool_turn_taxonomy("malformed json CUSTOM_CANARY_999", redact_fn=lambda s: s.replace("CUSTOM_CANARY_999", "[MASKED]"))
    assert "CUSTOM_CANARY_999" not in custom.detail and "[MASKED]" in custom.detail
    spoofed = (
        'malformed tool_call block raw={"cmd":"cat <<EOF; stalled; '
        'unauthorized tool; truncated_tool_call; upstream_repetition_loop"}'
    )
    assert classify_tool_turn_taxonomy(spoofed).kind == ToolTurnErrorKind.MALFORMED_JSON
    assert classify_tool_turn_error(spoofed).kind == ToolTurnErrorKind.PARSE_ERROR
    from core.tool_emulation import LiveParserError, StreamNormalizer, TOOL_CALL_OPEN

    norm = StreamNormalizer()
    _ = list(norm.feed(TOOL_CALL_OPEN) or ())
    with pytest.raises(LiveParserError):
        for _ in range(256):
            _ = list(norm.feed("x" * 65536) or ())


def test_taxonomy_word_boundaries_and_unauthorized_priority() -> None:
    """Word-boundary regex не путает oneOf/geofence и приоритизирует unauthorized."""
    assert classify_tool_turn_taxonomy("schema error: oneOf failed").kind is ToolTurnErrorKind.MALFORMED_JSON
    assert classify_tool_turn_taxonomy("unknown tool: geofence_lookup").kind is ToolTurnErrorKind.UNAUTHORIZED_TOOL
    assert classify_tool_turn_error("unauthorized tool: check_stalled_jobs").kind is ToolTurnErrorKind.UNAUTHORIZED_TOOL
    assert classify_tool_turn_error("unknown tool: upstream_repetition_loop").kind is ToolTurnErrorKind.UNAUTHORIZED_TOOL


def test_settle_decision_forced_stop_and_stall_error_invariants() -> None:
    """Инвариант: forced_stop допускает dispatch без error_kind; stall_error блокирует."""
    base = dict(now=50.0, calls_closed_ts=1.0, last_chunk_ts=1.0, last_open_chunk_ts=1.0, has_error=False, cap_cutoff=False, proc_exited=False, result_received=False, post_call_suppressed=False)
    states = [
        ToolTurnSettleState(**{**base, "has_calls": True, "has_open_tool_call": True}),
        ToolTurnSettleState(**{**base, "has_calls": False, "has_open_tool_call": True}),
        ToolTurnSettleState(**{**base, "has_calls": True, "has_open_tool_call": True, "proc_exited": True}),
        ToolTurnSettleState(**{**base, "has_calls": True, "has_open_tool_call": False}),
        ToolTurnSettleState(**{**base, "has_calls": True, "has_open_tool_call": False, "has_error": True}),
    ]
    assert evaluate_tool_turn_settle(states[0], ToolTurnSettleConfig(fail_closed_open_call=False)).action == "forced_stop"
    assert evaluate_tool_turn_settle(states[0], ToolTurnSettleConfig(fail_closed_open_call=True)).action == "stall_error"
    for cfg in (ToolTurnSettleConfig(fail_closed_open_call=False), ToolTurnSettleConfig(fail_closed_open_call=True)):
        for st in states:
            for dec in (evaluate_tool_turn_settle(st, cfg), evaluate_tool_turn_settle_fail_closed(st, cfg)):
                assert dec.action != "forced_stop" or (dec.dispatch_allowed and dec.error_kind == "")
                assert dec.action != "stall_error" or (not dec.dispatch_allowed and dec.error_kind and dec.error_message)


def test_stream_delivery_fsm_precommit_hold_boundaries() -> None:
    """Граница precommit hold активна в PRECOMMIT и отключена в LIVE/LEGACY."""
    fsm = _load_stream_delivery_fsm()
    state = fsm.initial_delivery_state(progressive=True, precommit_started_ms=1000.0, max_precommit_hold_ms=15000.0)
    assert state.phase == fsm.DeliveryPhase.PRECOMMIT
    assert fsm.is_precommit_hold_exceeded(state, 15999.0) is False
    assert fsm.is_precommit_hold_exceeded(state, 16000.0) is True
    live = fsm.DeliveryState(progressive=True, phase=fsm.DeliveryPhase.LIVE, precommit_started_ms=1000.0, max_precommit_hold_ms=15000.0)
    assert fsm.is_precommit_hold_exceeded(live, 99999.0) is False
    legacy = fsm.initial_delivery_state(progressive=False, precommit_started_ms=1000.0, max_precommit_hold_ms=15000.0)
    assert legacy.phase == fsm.DeliveryPhase.LEGACY_BUFFERED
    assert fsm.is_precommit_hold_exceeded(legacy, 99999.0) is False


def test_stream_delivery_fsm_reasoning_zero_ms_and_stale_epoch() -> None:
    """REASONING даёт flush_and_emit (0ms hold), а старый epoch -> drop_stale."""
    fsm = _load_stream_delivery_fsm()
    state = fsm.initial_delivery_state(progressive=True, precommit_started_ms=1000.0, max_precommit_hold_ms=15000.0)
    ev = fsm.DeliveryEvent(
        epoch=state.epoch, seq=1, kind=fsm.DeliveryEventKind.REASONING,
        channel="reasoning", payload="thinking step", deliverable=True, now_ms=1000.0,
    )
    next_state, actions = fsm.step_delivery(state, ev)
    assert len(actions) >= 1 and actions[0].kind == "flush_and_emit"
    assert next_state.phase == fsm.DeliveryPhase.PRECOMMIT
    sent_state = fsm.mark_sent(next_state, 1)
    assert sent_state.phase == fsm.DeliveryPhase.LIVE and sent_state.wire_committed
    epoch2 = fsm.DeliveryState(progressive=True, phase=fsm.DeliveryPhase.PRECOMMIT, epoch=2, precommit_started_ms=1000.0, max_precommit_hold_ms=15000.0)
    stale_ev = fsm.DeliveryEvent(
        epoch=1, seq=1, kind=fsm.DeliveryEventKind.REASONING,
        channel="reasoning", payload="stale chunk", deliverable=True, now_ms=1005.0,
    )
    after_stale, stale_actions = fsm.step_delivery(epoch2, stale_ev)
    assert len(stale_actions) >= 1 and stale_actions[0].kind == "drop_stale"
    assert after_stale.stale_dropped == 1 and after_stale.emitted_events == 0
