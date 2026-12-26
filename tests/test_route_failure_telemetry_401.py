"""Red-repro: телеметрия не должна маскировать клиентские 401/403/409 под 502."""

from __future__ import annotations

import pytest

from core.route_attempts import RouteRefusal
from core.route_failure_telemetry import classify_route_failure


@pytest.mark.parametrize("status", [401, 403, 409])
def test_refusal_status_is_preserved(status: int) -> None:
    result = classify_route_failure(RouteRefusal(status))
    assert (result.status_code, result.error_type) == (status, "RouteRefusal")


@pytest.mark.parametrize(
    ("status", "expected"),
    [(402, 402), (408, 408), (429, 429), (502, 502), (503, 503), (504, 504), (418, 502)],
)
def test_other_refusal_statuses_are_unchanged(status: int, expected: int) -> None:
    result = classify_route_failure(RouteRefusal(status))
    assert (result.status_code, result.error_type) == (expected, "RouteRefusal")


@pytest.mark.parametrize(
    ("error", "error_type"),
    [(RuntimeError("boom"), "RuntimeError"), (None, "UnknownError")],
)
def test_non_refusal_stays_internal_error(error: BaseException | None, error_type: str) -> None:
    result = classify_route_failure(error)
    assert (result.status_code, result.error_type) == (500, error_type)
