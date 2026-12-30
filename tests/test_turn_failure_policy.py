"""L1-тесты чистой политики классификации отказов хода (TurnFailurePolicy)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import dataclasses
import threading

import pytest

from core.turn_error_outcome import (
    FLAG_EARLY_STOP_ISOLATION,
    NEUTRAL_FORMAT_ERROR_KINDS,
    PASSTHROUGH_FORMAT_ERROR_CODES,
    TurnErrorClass,
    TurnFailureDecision,
    classify_neutral_format_error,
    classify_passthrough_format_error,
    classify_turn_failure,
    classify_v2_outcome_error,
    format_discard_reason,
    is_early_stop_isolation_enabled,
)


@dataclasses.dataclass(frozen=True, slots=True)
class _MatrixCase:
    """Вход и ожидаемое решение для табличного теста классификации."""

    error_kind: str | None
    expected: TurnFailureDecision
    state: str | None = None
    http_status: int | None = None
    error_text: str | None = None
    isolate_early_stop: bool = False


class _SimulatedQuarantineGate:
    """Детерминированный потокобезопасный гейт карантина без сокетов и sleep."""

    def __init__(self, *, max_start_fails: int = 3) -> None:
        self._lock = threading.Lock()
        self._max_start_fails = max_start_fails
        self.fails = 0
        self.quarantined = False

    def record_decision(self, decision: TurnFailureDecision) -> None:
        if not (decision.penalize_model and decision.record_failure):
            return
        with self._lock:
            self.fails += 1
            if self.fails >= self._max_start_fails:
                self.quarantined = True

    def serve_peer_status(self) -> int:
        with self._lock:
            return 503 if self.quarantined else 200


def _run_concurrent_burst(
    failure_decisions: list[TurnFailureDecision],
    *,
    peer_count: int = 10,
    max_start_fails: int = 3,
) -> tuple[_SimulatedQuarantineGate, list[int], list[int]]:
    """Прогнать всплеск отказов параллельно со сторонними запросами."""
    gate = _SimulatedQuarantineGate(max_start_fails=max_start_fails)
    total_workers = len(failure_decisions) + peer_count
    barrier = threading.Barrier(total_workers)

    def _apply_failure(decision: TurnFailureDecision) -> None:
        barrier.wait()
        gate.record_decision(decision)

    def _call_peer() -> int:
        barrier.wait()
        return gate.serve_peer_status()

    with ThreadPoolExecutor(max_workers=total_workers) as pool:
        fail_futures = [pool.submit(_apply_failure, item) for item in failure_decisions]
        peer_futures = [pool.submit(_call_peer) for _ in range(peer_count)]
        for fut in fail_futures:
            fut.result()
        during_statuses = [fut.result() for fut in peer_futures]

    after_statuses = [gate.serve_peer_status() for _ in range(peer_count)]
    return gate, during_statuses, after_statuses


def test_backward_compat_neutral_and_passthrough_exports() -> None:
    assert NEUTRAL_FORMAT_ERROR_KINDS == frozenset({
        "malformed_tool_call",
        "unclosed_tool_call",
        "unauthorized_tool_call",
    })
    assert "native_tool_early_stop" not in NEUTRAL_FORMAT_ERROR_KINDS
    for kind in NEUTRAL_FORMAT_ERROR_KINDS:
        assert classify_neutral_format_error(kind) == kind
    assert classify_neutral_format_error("native_tool_early_stop") is None
    assert classify_neutral_format_error("infra_error") is None
    assert classify_neutral_format_error(None) is None

    assert PASSTHROUGH_FORMAT_ERROR_CODES["tool_call_parse_error"] == "malformed_tool_call"
    assert classify_passthrough_format_error("upstream_tool_mode_violation") == "unauthorized_tool_call"
    assert classify_passthrough_format_error("native_tool_early_stop") is None
    assert format_discard_reason(None, "tool_call_parse_error") == "malformed_tool_call"
    assert format_discard_reason("native_tool_early_stop") is None
    assert classify_v2_outcome_error(RuntimeError("boom")) is None


def test_early_stop_flag_default_false_and_env_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG_EARLY_STOP_ISOLATION, raising=False)
    assert FLAG_EARLY_STOP_ISOLATION == "BRIDGE_EARLY_STOP_ISOLATION_ENABLED"
    assert is_early_stop_isolation_enabled() is False
    assert is_early_stop_isolation_enabled({}) is False

    for raw in ("1", "true", "TRUE", " True ", "yes", "YES", "on", "ON"):
        assert is_early_stop_isolation_enabled({FLAG_EARLY_STOP_ISOLATION: raw}) is True

    for raw in ("0", "false", "no", "off", "", "   ", "2", "enabled"):
        assert is_early_stop_isolation_enabled({FLAG_EARLY_STOP_ISOLATION: raw}) is False

    monkeypatch.setenv(FLAG_EARLY_STOP_ISOLATION, "true")
    assert is_early_stop_isolation_enabled() is True


def test_decision_is_immutable_and_enum_contract() -> None:
    assert set(TurnErrorClass) == {
        TurnErrorClass.OK,
        TurnErrorClass.FORMAT_DISCARD,
        TurnErrorClass.MODEL_BEHAVIOR_EARLY_STOP,
        TurnErrorClass.CLIENT_CAPACITY,
        TurnErrorClass.INFRA_QUOTA,
        TurnErrorClass.INFRA_PROCESS,
    }
    decision = classify_turn_failure("native_tool_early_stop", isolate_early_stop=True)
    assert dataclasses.is_dataclass(decision)
    assert not hasattr(decision, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(decision, "penalize_model", True)


_D = TurnFailureDecision
_C = TurnErrorClass
_MATRIX_CASES: tuple[_MatrixCase, ...] = (
    _MatrixCase("native_tool_early_stop", _D(_C.MODEL_BEHAVIOR_EARLY_STOP, False, False, "native_tool_early_stop"), isolate_early_stop=True),
    _MatrixCase(None, _D(_C.MODEL_BEHAVIOR_EARLY_STOP, False, False, "native_tool_early_stop"), error_text="native_tool_early_stop", isolate_early_stop=True),
    _MatrixCase("infra_error", _D(_C.MODEL_BEHAVIOR_EARLY_STOP, False, False, "native_tool_early_stop"), error_text="  native_tool_early_stop\n", isolate_early_stop=True),
    _MatrixCase("native_tool_early_stop", _D(_C.INFRA_PROCESS, True, True, "native_tool_early_stop"), isolate_early_stop=False),
    _MatrixCase(None, _D(_C.INFRA_PROCESS, True, True, "native_tool_early_stop"), error_text="native_tool_early_stop", isolate_early_stop=False),
    _MatrixCase("malformed_tool_call", _D(_C.FORMAT_DISCARD, False, False, "malformed_tool_call")),
    _MatrixCase("unclosed_tool_call", _D(_C.FORMAT_DISCARD, False, False, "unclosed_tool_call"), isolate_early_stop=True),
    _MatrixCase("unauthorized_tool_call", _D(_C.FORMAT_DISCARD, False, False, "unauthorized_tool_call")),
    _MatrixCase(None, _D(_C.CLIENT_CAPACITY, False, False, "http_413"), http_status=413),
    _MatrixCase("context_length_exceeded", _D(_C.CLIENT_CAPACITY, False, False, "context_length_exceeded"), http_status=413, isolate_early_stop=True),
    _MatrixCase(None, _D(_C.INFRA_QUOTA, True, True, "http_429"), http_status=429, isolate_early_stop=True),
    _MatrixCase("quota_exceeded", _D(_C.INFRA_QUOTA, True, True, "quota_exceeded"), isolate_early_stop=True),
    _MatrixCase("rate_limit", _D(_C.INFRA_QUOTA, True, True, "rate_limit"), http_status=429),
    _MatrixCase("infra_error", _D(_C.INFRA_PROCESS, True, True, "infra_error"), isolate_early_stop=True),
    _MatrixCase("rc_non_zero", _D(_C.INFRA_PROCESS, True, True, "rc_non_zero"), isolate_early_stop=True),
    _MatrixCase(None, _D(_C.INFRA_PROCESS, True, True, "infra_process"), isolate_early_stop=True),
    _MatrixCase("unknown_error_kind", _D(_C.INFRA_PROCESS, True, True, "unknown_error_kind"), isolate_early_stop=True),
    _MatrixCase(None, _D(_C.OK, False, False, "ok"), state="ok"),
    _MatrixCase(None, _D(_C.OK, False, False, "ok"), state="completed", http_status=200, isolate_early_stop=True),
    _MatrixCase(None, _D(_C.INFRA_PROCESS, True, True, "http_500"), state="ok", http_status=500, isolate_early_stop=True),
)


@pytest.mark.parametrize("case", _MATRIX_CASES)
def test_classify_turn_failure_matrix(case: _MatrixCase) -> None:
    decision = classify_turn_failure(
        case.error_kind,
        state=case.state,
        http_status=case.http_status,
        error_text=case.error_text,
        isolate_early_stop=case.isolate_early_stop,
    )
    assert decision == case.expected


def test_parallel_peers_zero_503_during_six_early_stops_when_isolated() -> None:
    decisions = [
        classify_turn_failure("native_tool_early_stop", isolate_early_stop=True)
        if i % 2 == 0
        else classify_turn_failure(None, error_text="native_tool_early_stop", isolate_early_stop=True)
        for i in range(6)
    ]
    gate, during_statuses, after_statuses = _run_concurrent_burst(decisions, peer_count=10)
    assert gate.quarantined is False
    assert gate.fails == 0
    assert during_statuses.count(503) == 0
    assert after_statuses == [200] * 10


def test_kill_switch_off_keeps_early_stop_quarantine_behavior() -> None:
    decisions = [
        classify_turn_failure("native_tool_early_stop", isolate_early_stop=False)
        for _ in range(6)
    ]
    gate, _, after_statuses = _run_concurrent_burst(decisions, peer_count=10)
    assert gate.quarantined is True
    assert gate.fails == 6
    assert after_statuses == [503] * 10


@pytest.mark.parametrize(
    ("error_kind", "http_status", "expected_cls"),
    [
        (None, 429, TurnErrorClass.INFRA_QUOTA),
        ("infra_error", None, TurnErrorClass.INFRA_PROCESS),
    ],
)
def test_real_429_and_infra_error_still_quarantine_100_percent(
    error_kind: str | None,
    http_status: int | None,
    expected_cls: TurnErrorClass,
) -> None:
    decisions = [
        classify_turn_failure(error_kind, http_status=http_status, isolate_early_stop=True)
        for _ in range(6)
    ]
    assert all(d.error_class is expected_cls for d in decisions)
    gate, _, after_statuses = _run_concurrent_burst(decisions, peer_count=10)
    assert gate.quarantined is True
    assert gate.fails == 6
    assert after_statuses == [503] * 10
