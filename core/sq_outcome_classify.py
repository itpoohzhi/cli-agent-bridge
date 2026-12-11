"""Чистый классификатор исходов маршрутных попыток для Smart Queue."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.routing_contract import PreSendTransientError
from core.sq_types import Outcome

_TRANSPORT_ERRORS = (OSError, PreSendTransientError, AdapterPreSendError)
_STATUS_OUTCOMES: dict[int, Outcome] = {429: Outcome.FAIL_429, 503: Outcome.FAIL_503}


@runtime_checkable
class _HasStatusCode(Protocol):
    @property
    def status_code(self) -> int: ...


@runtime_checkable
class _HasSqEligibility(Protocol):
    @property
    def sq_outcome_eligible(self) -> object: ...


def classify_sq_outcome(
    error: BaseException | None,
    *,
    state_status_code: int = 0,
    timed_out: bool = False,
    truncated: bool = False,
    is_route_refusal: bool = False,
) -> Outcome | None:
    """Классифицирует исход попытки в Outcome или None для локальных отказов."""
    if isinstance(error, BrokenPipeError) or (
        isinstance(error, _HasSqEligibility) and error.sq_outcome_eligible is False
    ):
        return None
    if timed_out or isinstance(error, TimeoutError):
        return Outcome.FAIL_TIMEOUT
    status = (
        error.status_code
        if is_route_refusal and isinstance(error, _HasStatusCode)
        else state_status_code
    )
    status_outcome = _STATUS_OUTCOMES.get(status)
    if is_route_refusal and status_outcome is not None:
        return status_outcome
    if truncated or isinstance(error, _TRANSPORT_ERRORS):
        return Outcome.FAIL_TRANSPORT
    if status_outcome is not None:
        return status_outcome
    return (
        Outcome.SUCCESS
        if error is None and 200 <= status < 300
        else Outcome.FAIL_OTHER
    )
