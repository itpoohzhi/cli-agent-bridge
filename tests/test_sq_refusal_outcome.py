"""Интеграционные тесты записи исходов Smart Queue из _record_sq_outcome."""

from __future__ import annotations

import ast
from http import HTTPStatus
from pathlib import Path
from typing import cast

import pytest

from core import route_attempts
from core.passthrough_adapter_runtime import PassthroughRouteRefusal
from core.refusal_policy import SQGateRefusal
from core.route_attempts import (
    AttemptCancelled,
    AttemptPhase,
    AttemptState,
    RouteRefusal,
    RouteUnavailable,
    _record_sq_outcome,
)
from core.routing_contract import PreSendTransientError
from core.sq_outcome_classify import classify_sq_outcome
from core.sq_types import Outcome, PairKey

_TEST_MODEL = "test-model"
_TEST_TRANSPORT = "test-transport"

class _FakeRuntime:
    """Двойник Smart Queue runtime для перехвата вызовов record_outcome."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._enabled = enabled
        self.calls: list[tuple[PairKey, Outcome, int | float | None]] = []

    def is_enabled(self) -> bool:
        """Возвращает признак активности Smart Queue."""
        return self._enabled

    def record_outcome(
        self,
        pair: PairKey,
        outcome: Outcome,
        *,
        retry_after_s: int | float | None = None,
    ) -> None:
        """Сохраняет переданный исход для последующих проверок."""
        self.calls.append((pair, outcome, retry_after_s))

def _patch_runtime(monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> _FakeRuntime:
    """Подменяет core.route_attempts.get_runtime на изолированный двойник."""
    runtime = _FakeRuntime(enabled=enabled)

    def _get_runtime() -> _FakeRuntime:
        return runtime

    monkeypatch.setattr(route_attempts, "get_runtime", _get_runtime)
    return runtime

def _active_state(*, status_code: int = 0) -> AttemptState:
    """Создаёт состояние начатой попытки в фазе COMMITTED."""
    return AttemptState(phase=AttemptPhase.COMMITTED, status_code=status_code)

@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PassthroughRouteRefusal(503, (), b"{}"), Outcome.FAIL_503),
        (PassthroughRouteRefusal(429, (), b"{}"), Outcome.FAIL_429),
        (RouteRefusal(503, (), b"{}"), Outcome.FAIL_503),
        (RouteRefusal(429, (), b"{}"), Outcome.FAIL_429),
    ],
)
def test_refusal_outcomes_recorded(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected: Outcome,
) -> None:
    """Проверяет запись FAIL_429/FAIL_503 для RouteRefusal и PassthroughRouteRefusal."""
    runtime = _patch_runtime(monkeypatch)
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(), error)
    assert runtime.calls == [(PairKey(_TEST_MODEL, _TEST_TRANSPORT), expected, None)]

def test_route_refusal_forwards_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет передачу заголовка Retry-After из RouteRefusal в record_outcome."""
    runtime = _patch_runtime(monkeypatch)
    error = RouteRefusal(503, (("Retry-After", "17"),), b"{}")
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(), error)
    assert runtime.calls == [(PairKey(_TEST_MODEL, _TEST_TRANSPORT), Outcome.FAIL_503, 17)]

def test_sq_gate_refusal_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет, что локальный отказ SQGateRefusal не попадает в Smart Queue."""
    runtime = _patch_runtime(monkeypatch)
    error = SQGateRefusal(503, (("Retry-After", "17"),), b"{}", error_code="model_penalized")
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(), error)
    assert runtime.calls == []

@pytest.mark.parametrize(
    "error",
    [
        PreSendTransientError("transient transport failure"),
        OSError("connection reset"),
    ],
)
def test_transport_errors_recorded_as_fail_transport(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """Проверяет классификацию PreSendTransientError и OSError в FAIL_TRANSPORT."""
    runtime = _patch_runtime(monkeypatch)
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(), error)
    assert runtime.calls == [
        (PairKey(_TEST_MODEL, _TEST_TRANSPORT), Outcome.FAIL_TRANSPORT, None),
    ]

@pytest.mark.parametrize(
    "error",
    [
        AttemptCancelled("cancelled"),
        RouteUnavailable("unavailable"),
        BrokenPipeError("broken pipe"),
    ],
)
def test_local_cancellation_and_unavailable_are_neutral(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    """Проверяет, что отмена, отсутствие маршрута и BrokenPipeError не записываются."""
    runtime = _patch_runtime(monkeypatch)
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(), error)
    assert runtime.calls == []

def test_eligible_phase_and_disabled_runtime_are_neutral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет игнорирование неначатой попытки и отключённого Smart Queue."""
    enabled_runtime = _patch_runtime(monkeypatch, enabled=True)
    _record_sq_outcome(
        _TEST_MODEL,
        _TEST_TRANSPORT,
        AttemptState(phase=AttemptPhase.ELIGIBLE),
        RouteRefusal(503, (), b"{}"),
    )
    assert enabled_runtime.calls == []

    disabled_runtime = _patch_runtime(monkeypatch, enabled=False)
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(status_code=200), None)
    assert disabled_runtime.calls == []

def test_success_outcome_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет запись Outcome.SUCCESS для 200 ответа в фазе COMMITTED."""
    runtime = _patch_runtime(monkeypatch)
    _record_sq_outcome(_TEST_MODEL, _TEST_TRANSPORT, _active_state(status_code=200), None)
    assert runtime.calls == [
        (PairKey(_TEST_MODEL, _TEST_TRANSPORT), Outcome.SUCCESS, None),
    ]

def test_route_attempts_no_refusal_policy_import_and_loc_within_base() -> None:
    """Проверяет отсутствие импорта core.refusal_policy и LOC не выше базы 587."""
    source_path = Path(__file__).resolve().parents[1] / "core" / "route_attempts.py"
    source = source_path.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 587

    tree = ast.parse(source, filename=str(source_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("core.refusal_policy")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            assert not module.startswith("core.refusal_policy")
            if module == "core":
                assert all(alias.name != "refusal_policy" for alias in node.names)

def test_passthrough_refusal_is_not_transport_error() -> None:
    """Отказ апстрима 503/429 не должен притворяться транспортной ошибкой."""
    from core.backend_adapter import PreSendTransientError

    error = PassthroughRouteRefusal(503, (), b"")
    assert not isinstance(error, PreSendTransientError)
    assert not isinstance(error, OSError)
    assert isinstance(error, RouteRefusal)

class _Refusal(Exception):
    """Минимальное исключение отказа с произвольным status_code."""

    def __init__(self, message: str, status_code: object) -> None:
        super().__init__(message)
        self.status_code = status_code

@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (HTTPStatus.UNAUTHORIZED, Outcome.FAIL_TERMINAL),
        (HTTPStatus.FORBIDDEN, Outcome.FAIL_TERMINAL),
        (HTTPStatus.TOO_MANY_REQUESTS, Outcome.FAIL_429),
        (HTTPStatus.SERVICE_UNAVAILABLE, Outcome.FAIL_503),
        (HTTPStatus.OK, Outcome.FAIL_OTHER),
        (True, Outcome.FAIL_OTHER),
    ],
)
def test_route_refusal_http_status_enum_and_bool_guard(
    code: object,
    expected: Outcome,
) -> None:
    """Cycle 2: HTTPStatus IntEnum распознаётся, а bool отбрасывается как FAIL_OTHER."""
    assert classify_sq_outcome(_Refusal("x", code), is_route_refusal=True) is expected

def test_route_refusal_record_sq_outcome_http_status_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет запись FAIL_TERMINAL для RouteRefusal с HTTPStatus.UNAUTHORIZED."""
    runtime = _patch_runtime(monkeypatch)
    _record_sq_outcome(
        _TEST_MODEL,
        _TEST_TRANSPORT,
        _active_state(status_code=0),
        RouteRefusal(cast(int, HTTPStatus.UNAUTHORIZED), (), b"{}"),
    )
    assert runtime.calls == [
        (PairKey(_TEST_MODEL, _TEST_TRANSPORT), Outcome.FAIL_TERMINAL, None),
    ]
