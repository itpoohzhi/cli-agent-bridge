from __future__ import annotations

from typing import Protocol, runtime_checkable

from core.routing_contract import PreSendTransientError
from core.sq_types import Outcome

_TRANSPORT_ERRORS = (OSError, PreSendTransientError)
_TERMINAL_STATUS_CODES = frozenset({401, 403})
_STDIO_SUCCESS_CODES = frozenset({0, 200})
_HTTP_STATUS_OUTCOMES: dict[int, Outcome] = {
    429: Outcome.FAIL_429,
    503: Outcome.FAIL_503,
    500: Outcome.FAIL_TRANSPORT,
    502: Outcome.FAIL_TRANSPORT,
    504: Outcome.FAIL_TRANSPORT,
}
_STDIO_STATUS_OUTCOMES: dict[int, Outcome] = {
    429: Outcome.FAIL_429,
    503: Outcome.FAIL_503,
}
_TERMINAL_MARKERS: tuple[tuple[str, str], ...] = (
    ("eligibility check failed", "terminal_eligibility"),
    ("policy_violation", "terminal_policy"),
    ("invalid_api_key", "terminal_auth"),
    ("permission_denied", "terminal_auth"),
    ("unauthorized", "terminal_auth"),
    ("forbidden", "terminal_auth"),
)

@runtime_checkable
class _HasStatusCode(Protocol):
    @property
    def status_code(self) -> object: ...

@runtime_checkable
class _HasSqEligibility(Protocol):
    @property
    def sq_outcome_eligible(self) -> object: ...

@runtime_checkable
class _HasResponseBody(Protocol):
    @property
    def response_body(self) -> object: ...

@runtime_checkable
class _HasBody(Protocol):
    @property
    def body(self) -> object: ...

def _normalize_body(body: str | bytes) -> str:
    """Приводит строковое или байтовое тело ответа к нижнему регистру."""
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace").lower()
    return body.lower()

def _coerce_text(value: object) -> str:
    """Извлекает текст из строки или байтов, игнорируя прочие типы."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return ""

def _match_terminal_tag(body: str | bytes) -> str | None:
    """Возвращает безопасный тег терминального маркера в теле или None."""
    lowered = _normalize_body(body)
    for marker, tag in _TERMINAL_MARKERS:
        if marker in lowered:
            return tag
    return None

def _is_presend(error: BaseException | None) -> bool:
    """Проверяет, является ли ошибка транзиентной до отправки запроса."""
    return isinstance(error, PreSendTransientError)

def _is_ineligible(error: BaseException | None) -> bool:
    """Проверяет локальный отказ, не относящийся к доступности маршрута."""
    if isinstance(error, BrokenPipeError):
        return True
    return isinstance(error, _HasSqEligibility) and error.sq_outcome_eligible is False

def _extract_error_text(error: BaseException) -> str:
    """Собирает текст ошибки из response_body, body и str(error)."""
    raw_parts: list[str] = []
    if isinstance(error, _HasResponseBody):
        raw_parts.append(_coerce_text(error.response_body))
    if isinstance(error, _HasBody):
        raw_parts.append(_coerce_text(error.body))
    raw_parts.append(str(error))
    return "\n".join(part for part in raw_parts if part)

def terminal_reason_tag(status_code: int = 0, body: str | bytes = "") -> str:
    """Возвращает безопасный тег причины терминального отказа без сырого текста."""
    matched = _match_terminal_tag(body)
    if matched is not None:
        return matched
    if status_code in _TERMINAL_STATUS_CODES:
        return "terminal_auth"
    return "terminal_auth"

def classify_http_outcome(
    status_code: int,
    body: str | bytes = "",
    *,
    fallback: Outcome = Outcome.FAIL_TRANSPORT,
) -> Outcome:
    """Классифицирует HTTP-ответ в Outcome с учётом терминальных маркеров."""
    if 200 <= status_code < 300:
        return Outcome.SUCCESS
    if status_code in _TERMINAL_STATUS_CODES or _match_terminal_tag(body) is not None:
        return Outcome.FAIL_TERMINAL
    return _HTTP_STATUS_OUTCOMES.get(status_code, fallback)

def classify_stdio_outcome(code: int, output: str = "") -> Outcome:
    """Классифицирует код и вывод stdio-вызова в Outcome."""
    if code in _STDIO_SUCCESS_CODES:
        return Outcome.SUCCESS
    if code in _TERMINAL_STATUS_CODES or _match_terminal_tag(output) is not None:
        return Outcome.FAIL_TERMINAL
    return _STDIO_STATUS_OUTCOMES.get(code, Outcome.FAIL_TRANSPORT)

def _classify_route_refusal(error: BaseException) -> Outcome | None:
    """Классифицирует отказ маршрута при наличии целого HTTP-статуса."""
    if not isinstance(error, _HasStatusCode):
        return None
    status = error.status_code
    if isinstance(status, int) and not isinstance(status, bool):
        fallback = Outcome.FAIL_TRANSPORT if _is_presend(error) else Outcome.FAIL_OTHER
        outcome = classify_http_outcome(
            status,
            _extract_error_text(error),
            fallback=fallback,
        )
        return None if outcome is Outcome.SUCCESS else outcome
    return None

def _classify_error_outcome(
    error: BaseException,
    *,
    truncated: bool,
    is_route_refusal: bool,
    state_status_code: int = 0,
) -> Outcome:
    """Классифицирует непустую ошибку попытки в Outcome."""
    if is_route_refusal:
        refusal_outcome = _classify_route_refusal(error)
        if refusal_outcome is not None:
            return refusal_outcome
    if _match_terminal_tag(_extract_error_text(error)) is not None:
        return Outcome.FAIL_TERMINAL
    if truncated or isinstance(error, _TRANSPORT_ERRORS):
        return Outcome.FAIL_TRANSPORT
    if state_status_code != 0:
        http_out = classify_http_outcome(
            state_status_code, fallback=Outcome.FAIL_OTHER
        )
        return Outcome.FAIL_OTHER if http_out is Outcome.SUCCESS else http_out
    return Outcome.FAIL_OTHER

def classify_sq_outcome(
    error: BaseException | None,
    *,
    state_status_code: int = 0,
    timed_out: bool = False,
    truncated: bool = False,
    is_route_refusal: bool = False,
) -> Outcome | None:
    """Классифицирует исход попытки в Outcome или None для локальных отказов."""
    if _is_ineligible(error):
        return None
    if timed_out or isinstance(error, TimeoutError):
        return Outcome.FAIL_TIMEOUT
    if error is not None:
        return _classify_error_outcome(
            error,
            truncated=truncated,
            is_route_refusal=is_route_refusal,
            state_status_code=state_status_code,
        )
    if truncated:
        return Outcome.FAIL_TRANSPORT
    return classify_http_outcome(state_status_code, fallback=Outcome.FAIL_OTHER)

__all__ = (
    "classify_http_outcome",
    "classify_sq_outcome",
    "classify_stdio_outcome",
    "terminal_reason_tag",
)
