from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.routing_contract import PreSendTransientError
from core.sq_outcome_classify import classify_http_outcome, classify_sq_outcome
from core.sq_types import Outcome

TERMINAL_MARKERS = (
    "eligibility check failed",
    "policy_violation",
    "invalid_api_key",
)

class _RouteRefusalStub(Exception):
    """Тестовый двойник обычного RouteRefusal с HTTP-статусом."""

    def __init__(self, status_code: int, message: str | None = None) -> None:
        text = message if message is not None else f"route refusal {status_code}"
        super().__init__(text)
        self.status_code: int = status_code

class _PassthroughRefusalStub(PreSendTransientError):
    """Тестовый двойник PassthroughRouteRefusal поверх PreSendTransientError."""

    def __init__(self, status_code: int) -> None:
        Exception.__init__(self, f"passthrough refusal {status_code}")
        self.status_code: int | None = status_code

class _AdapterPassthroughRefusalStub(AdapterPreSendError):
    """Тестовый двойник отказа поверх backend_adapter.PreSendTransientError."""

    def __init__(self, status_code: int) -> None:
        Exception.__init__(self, f"adapter passthrough refusal {status_code}")
        self.status_code: int = status_code

class _PreSendErrorStub(PreSendTransientError):
    """Тестовый двойник PreSendTransientError без отказа маршрута."""

    def __init__(self) -> None:
        Exception.__init__(self, "pre-send transient")

class _AdapterPreSendErrorStub(AdapterPreSendError):
    """Тестовый двойник backend_adapter.PreSendTransientError."""

    def __init__(self) -> None:
        Exception.__init__(self, "adapter pre-send transient")

class _IneligibleError(Exception):
    """Локальный отказ с флагом sq_outcome_eligible = False на уровне класса."""

    sq_outcome_eligible: bool = False

class _IneligibleRefusal(_PassthroughRefusalStub):
    """Локальный отказ с флагом sq_outcome_eligible = False на экземпляре."""

    def __init__(self, status_code: int) -> None:
        super().__init__(status_code)
        self.sq_outcome_eligible: bool = False

class _RuntimeWithStatus(RuntimeError):
    """Произвольный RuntimeError с атрибутом status_code."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"runtime error {status_code}")
        self.status_code: int = status_code

def test_passthrough_route_refusal_503_and_429() -> None:
    """PassthroughRouteRefusal(503/429) классифицируется до PreSendTransientError."""
    assert (
        classify_sq_outcome(_PassthroughRefusalStub(503), is_route_refusal=True)
        is Outcome.FAIL_503
    )
    assert (
        classify_sq_outcome(_PassthroughRefusalStub(429), is_route_refusal=True)
        is Outcome.FAIL_429
    )
    assert (
        classify_sq_outcome(_AdapterPassthroughRefusalStub(503), is_route_refusal=True)
        is Outcome.FAIL_503
    )
    assert (
        classify_sq_outcome(_AdapterPassthroughRefusalStub(429), is_route_refusal=True)
        is Outcome.FAIL_429
    )

def test_passthrough_route_refusal_non_429_503_falls_back_to_transport() -> None:
    """PassthroughRouteRefusal с прочим статусом попадает в FAIL_TRANSPORT."""
    assert (
        classify_sq_outcome(_PassthroughRefusalStub(500), is_route_refusal=True)
        is Outcome.FAIL_TRANSPORT
    )

def test_regular_route_refusal_503_429_and_other() -> None:
    """RouteRefusal: 503/429, 500/502/504 -> FAIL_TRANSPORT, прочие -> FAIL_OTHER."""
    assert (
        classify_sq_outcome(_RouteRefusalStub(503), is_route_refusal=True)
        is Outcome.FAIL_503
    )
    assert (
        classify_sq_outcome(_RouteRefusalStub(429), is_route_refusal=True)
        is Outcome.FAIL_429
    )
    for code in (500, 502, 504):
        assert (
            classify_sq_outcome(_RouteRefusalStub(code), is_route_refusal=True)
            is Outcome.FAIL_TRANSPORT
        )
    assert (
        classify_sq_outcome(_RouteRefusalStub(400), is_route_refusal=True)
        is Outcome.FAIL_OTHER
    )

@pytest.mark.parametrize("status_code", [401, 403])
def test_terminal_401_and_403_refusal_and_state_status(status_code: int) -> None:
    """HTTP 401/403 на RouteRefusal и state_status_code дают FAIL_TERMINAL."""
    assert (
        classify_sq_outcome(_RouteRefusalStub(status_code), is_route_refusal=True)
        is Outcome.FAIL_TERMINAL
    )
    assert (
        classify_sq_outcome(None, state_status_code=status_code)
        is Outcome.FAIL_TERMINAL
    )

@pytest.mark.parametrize("marker", TERMINAL_MARKERS)
def test_terminal_markers_and_2xx_guard(marker: str) -> None:
    """Маркеры терминального отказа дают FAIL_TERMINAL, а 2xx без ошибки — SUCCESS."""
    assert (
        classify_sq_outcome(
            _RouteRefusalStub(400, f"upstream error: {marker}"),
            is_route_refusal=True,
        ),
        classify_http_outcome(200, marker),
        classify_sq_outcome(None, state_status_code=200),
        classify_sq_outcome(
            _RouteRefusalStub(200, marker),
            state_status_code=200,
            is_route_refusal=True,
        ),
        classify_sq_outcome(RuntimeError(marker), state_status_code=200),
    ) == (
        Outcome.FAIL_TERMINAL,
        Outcome.SUCCESS,
        Outcome.SUCCESS,
        Outcome.FAIL_TERMINAL,
        Outcome.FAIL_TERMINAL,
    )

def test_presend_transient_without_route_refusal_is_transport() -> None:
    """PreSendTransientError без флага отказа маршрута даёт FAIL_TRANSPORT."""
    assert classify_sq_outcome(_PreSendErrorStub()) is Outcome.FAIL_TRANSPORT
    assert classify_sq_outcome(_AdapterPreSendErrorStub()) is Outcome.FAIL_TRANSPORT
    assert (
        classify_sq_outcome(_PreSendErrorStub(), state_status_code=503)
        is Outcome.FAIL_TRANSPORT
    )

def test_os_error_and_truncated_are_transport() -> None:
    """OSError и флаг truncated классифицируются как FAIL_TRANSPORT."""
    assert classify_sq_outcome(OSError("connection reset")) is Outcome.FAIL_TRANSPORT
    assert (
        classify_sq_outcome(None, state_status_code=200, truncated=True)
        is Outcome.FAIL_TRANSPORT
    )
    assert (
        classify_sq_outcome(None, state_status_code=503, truncated=True)
        is Outcome.FAIL_TRANSPORT
    )

def test_timeout_error_and_timed_out_flag() -> None:
    """TimeoutError и timed_out=True имеют приоритет над transport и статусами."""
    assert classify_sq_outcome(TimeoutError("deadline")) is Outcome.FAIL_TIMEOUT
    assert (
        classify_sq_outcome(None, state_status_code=200, timed_out=True)
        is Outcome.FAIL_TIMEOUT
    )
    assert (
        classify_sq_outcome(
            _PassthroughRefusalStub(503),
            timed_out=True,
            is_route_refusal=True,
        )
        is Outcome.FAIL_TIMEOUT
    )

def test_ineligible_and_broken_pipe_return_none() -> None:
    """Ошибки с sq_outcome_eligible=False и BrokenPipeError исключаются из SQ."""
    assert classify_sq_outcome(_IneligibleError("cancelled")) is None
    assert classify_sq_outcome(_IneligibleError("cancelled"), timed_out=True) is None
    assert classify_sq_outcome(_IneligibleRefusal(503), is_route_refusal=True) is None
    assert classify_sq_outcome(BrokenPipeError("client closed")) is None

def test_arbitrary_runtime_error_with_status_code_ignored_without_flag() -> None:
    """RuntimeError со status_code без is_route_refusal даёт FAIL_OTHER."""
    assert classify_sq_outcome(_RuntimeWithStatus(503)) is Outcome.FAIL_OTHER
    assert classify_sq_outcome(_RuntimeWithStatus(429)) is Outcome.FAIL_OTHER

def test_success_and_state_status_fallbacks() -> None:
    """Проверяет SUCCESS (2xx) и классификацию по state_status_code без ошибки."""
    assert classify_sq_outcome(None, state_status_code=200) is Outcome.SUCCESS
    assert classify_sq_outcome(None, state_status_code=204) is Outcome.SUCCESS
    assert classify_sq_outcome(None, state_status_code=429) is Outcome.FAIL_429
    assert classify_sq_outcome(None, state_status_code=503) is Outcome.FAIL_503
    for code in (500, 502, 504):
        assert (
            classify_sq_outcome(None, state_status_code=code)
            is Outcome.FAIL_TRANSPORT
        )
    assert classify_sq_outcome(None, state_status_code=0) is Outcome.FAIL_OTHER
    assert (
        classify_sq_outcome(RuntimeError("boom"), state_status_code=200)
        is Outcome.FAIL_OTHER
    )

def test_module_does_not_import_route_attempts_or_refusal_policy() -> None:
    """Классификатор не импортирует core.route_attempts и core.refusal_policy."""
    source_path = (
        Path(__file__).resolve().parent.parent / "core" / "sq_outcome_classify.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden = ("core.route_attempts", "core.refusal_policy")
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.append(module)
            imported.extend(f"{module}.{alias.name}" for alias in node.names)
    for target in imported:
        assert not any(
            target == blocked or target.startswith(f"{blocked}.")
            for blocked in forbidden
        ), f"Запрещённый импорт в sq_outcome_classify.py: {target}"

@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, Outcome.FAIL_TERMINAL),
        (403, Outcome.FAIL_TERMINAL),
        (429, Outcome.FAIL_429),
        (503, Outcome.FAIL_503),
        (200, Outcome.FAIL_OTHER),
    ],
)
def test_error_with_state_status_code_preserves_terminal_and_429_503(
    status_code: int, expected: Outcome
) -> None:
    """Ошибка с state_status_code сохраняет 401/403/429/503."""
    assert (
        classify_sq_outcome(RuntimeError("upstream error"), state_status_code=status_code)
        is expected
    )

def test_error_with_state_status_code_preserves_priorities() -> None:
    """Timeout, transport, truncated и ineligible приоритетнее state_status_code."""
    assert (
        classify_sq_outcome(TimeoutError("t"), state_status_code=503),
        classify_sq_outcome(OSError("e"), state_status_code=503),
        classify_sq_outcome(RuntimeError("x"), state_status_code=403, truncated=True),
        classify_sq_outcome(_IneligibleError("c"), state_status_code=503),
    ) == (Outcome.FAIL_TIMEOUT, Outcome.FAIL_TRANSPORT, Outcome.FAIL_TRANSPORT, None)

@pytest.mark.parametrize(
    ("exc", "truncated", "expected"),
    [
        (_RouteRefusalStub(200), False, Outcome.FAIL_OTHER),
        (_RouteRefusalStub(204), False, Outcome.FAIL_OTHER),
        (_RouteRefusalStub(200), True, Outcome.FAIL_TRANSPORT),
        (_PassthroughRefusalStub(200), False, Outcome.FAIL_TRANSPORT),
        (_PassthroughRefusalStub(204), True, Outcome.FAIL_TRANSPORT),
    ],
)
def test_route_refusal_2xx_never_returns_success(
    exc: Exception, truncated: bool, expected: Outcome
) -> None:
    """RouteRefusal с 2xx никогда не возвращает SUCCESS."""
    assert (
        classify_sq_outcome(exc, truncated=truncated, is_route_refusal=True)
        is expected
    )
