"""Ошибки GoPro: очистка секретов, классификация и кадры ошибки OpenAI.

Чистый модуль без сети и I/O: факты апстрима (HTTP-статус, транспортный сбой,
маркер цензуры, превышение лимита байтов) превращаются в ``GoProErrorMapping``,
а затем в JSON-тело или SSE-кадр ошибки OpenAI. Эксплуатационные величины
(лимиты байтов, ``retry_after_s``) приходят из SSOT ``core/gopro_limits.py``;
литералы ниже — только коды HTTP (RFC 9110) и слаги ошибок OpenAI. Текст всегда
очищается от Bearer/Basic, полей авторизации и значений приватного .env.

Отказ слота ДО первого байта ответа поднимается как ``PreSendTransientError``
(AD-007), а ``RouteRefusal`` формирует транспортный слой по ``status_code``
готового маппинга; после первого байта отдаётся кадр ошибки OpenAI.
"""

from __future__ import annotations

import json
import re
import ssl
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, final, override

from core.backend_adapter import PreSendTransientError

__all__ = [
    "CENSOR_FINISH_REASONS",
    "GoProErrorMapping",
    "GoProUpstreamError",
    "is_censor_marker",
    "map_transport_failure",
    "map_upstream_status",
    "openai_error_body",
    "openai_error_sse",
    "presend_concurrency_error",
    "presend_transport_error",
    "request_body_too_large",
    "response_body_too_large",
    "scrub_secrets",
    "upstream_invalid_response",
    "upstream_premature_length",
    "upstream_response_filter",
]

_REDACTED: Final[str] = "[REDACTED]"

# Коды состояния HTTP — семантика протокола (RFC 9110), не пороги настройки.
_HTTP_BAD_REQUEST: Final[int] = 400
_HTTP_UNAUTHORIZED: Final[int] = 401
_HTTP_FORBIDDEN: Final[int] = 403
_HTTP_REQUEST_TIMEOUT: Final[int] = 408
_HTTP_PAYLOAD_TOO_LARGE: Final[int] = 413
_HTTP_UNPROCESSABLE_ENTITY: Final[int] = 422
_HTTP_TOO_MANY_REQUESTS: Final[int] = 429
_HTTP_INTERNAL: Final[int] = 500
_HTTP_BAD_GATEWAY: Final[int] = 502
_HTTP_UNAVAILABLE: Final[int] = 503
_HTTP_GATEWAY_TIMEOUT: Final[int] = 504

_AUTH_STATUSES: Final[frozenset[int]] = frozenset({_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN})
_TIMEOUT_STATUSES: Final[frozenset[int]] = frozenset(
    {_HTTP_REQUEST_TIMEOUT, _HTTP_GATEWAY_TIMEOUT}
)
_RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset(
    {_HTTP_INTERNAL, _HTTP_BAD_GATEWAY, _HTTP_UNAVAILABLE}
)
CENSOR_FINISH_REASONS: Final[frozenset[str]] = frozenset(
    {"response_filter", "blacklist"}
)

_SECRET_KEYS: Final[str] = (
    r"(?i)\b(authorization|access_token|refresh_token|api_key|client_secret"
    + r"|client_id|password|secret|token|tok)([\"']?\s*[:=]\s*)"
)
_BEARER_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_BASIC_RE: Final[re.Pattern[str]] = re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=-]+")
_SECRET_QUOTED_RE: Final[re.Pattern[str]] = re.compile(
    _SECRET_KEYS + r"([\"'])[^\"']*\3"
)
_SECRET_BARE_RE: Final[re.Pattern[str]] = re.compile(
    _SECRET_KEYS + r"[^\s\"',;&}]+(?:\s+" + re.escape(_REDACTED) + r")*"
)
_ENV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([A-Za-z0-9_]*(?:PASS|PASSWORD|SECRET|TOKEN|CLIENT_ID|API_KEY)"
    + r"[A-Za-z0-9_]*)\s*=\s*[^\s\"',;&]+"
)


def scrub_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Маскирует Bearer/Basic, поля авторизации, env-секреты и известные значения."""
    scrubbed = _BEARER_RE.sub("Bearer " + _REDACTED, text)
    scrubbed = _BASIC_RE.sub("Basic " + _REDACTED, scrubbed)
    scrubbed = _SECRET_QUOTED_RE.sub(r"\1\2\3" + _REDACTED + r"\3", scrubbed)
    scrubbed = _SECRET_BARE_RE.sub(r"\1\2" + _REDACTED, scrubbed)
    scrubbed = _ENV_SECRET_RE.sub(r"\1=" + _REDACTED, scrubbed)
    known = sorted({item for item in extra_secrets if item}, key=len, reverse=True)
    for secret in known:
        scrubbed = scrubbed.replace(secret, _REDACTED)
    return scrubbed


def is_censor_marker(value: object) -> bool:
    """True для маркеров цензуры апстрима (fail-closed, регистр не важен)."""
    return isinstance(value, str) and value.strip().lower() in CENSOR_FINISH_REASONS


@dataclass(frozen=True, slots=True)
class GoProErrorMapping:
    """Решение об ошибке: HTTP-статус, слаг OpenAI, политика повтора/failover."""

    status_code: int
    code: str
    error_type: str
    message: str
    retryable: bool
    failover: bool
    retry_after_s: float | None = None


@final
class GoProUpstreamError(RuntimeError):
    """Ошибка апстрима с готовым маппингом: адаптер отдаёт ответ 1:1."""

    mapping: GoProErrorMapping

    @override
    def __init__(self, mapping: GoProErrorMapping) -> None:
        super().__init__(mapping.message)
        self.mapping = mapping


def _with_detail(prefix: str, detail: str) -> str:
    """Склеивает префикс и уже очищенную деталь явной конкатенацией."""
    return prefix + (": " + detail if detail else "")


def upstream_response_filter(
    detail: str = "", *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Цензура апстрима (response_filter/blacklist) -> fail-closed HTTP 502."""
    message = scrub_secrets(detail, extra_secrets)
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, "upstream_response_filter", "server_error",
        _with_detail("Upstream content filter blocked the response", message),
        retryable=False, failover=True,
    )


def upstream_invalid_response(
    detail: str = "", *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Нераспознанный ответ апстрима -> fail-closed HTTP 502."""
    message = scrub_secrets(detail, extra_secrets)
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, "upstream_invalid_response", "server_error",
        _with_detail("Upstream returned an unrecognized payload", message),
        retryable=False, failover=True,
    )


def upstream_premature_length(
    detail: str = "", *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Short reasoning-only length termination before commit -> retryable HTTP 502."""
    message = scrub_secrets(detail, extra_secrets)
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, "upstream_premature_length", "server_error",
        _with_detail("Upstream terminated prematurely with finish_reason=length", message),
        retryable=True, failover=True,
    )


def request_body_too_large(
    observed_bytes: int, limit_bytes: int, *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Тело запроса больше лимита SSOT -> HTTP 413 до отправки (без failover)."""
    detail = f"Request body of {observed_bytes} bytes exceeds limit {limit_bytes}"
    return GoProErrorMapping(
        _HTTP_PAYLOAD_TOO_LARGE, "payload_too_large", "invalid_request_error",
        scrub_secrets(detail, extra_secrets), retryable=False, failover=False,
    )


def response_body_too_large(
    observed_bytes: int, limit_bytes: int, *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Ответ апстрима больше лимита SSOT -> HTTP 502 (fail-closed обрыв)."""
    detail = f"Upstream response of {observed_bytes} bytes exceeds limit {limit_bytes}"
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, "upstream_response_too_large", "server_error",
        scrub_secrets(detail, extra_secrets), retryable=False, failover=True,
    )


_STATUS_RULES: Final[dict[int, tuple[int, str, str, str, bool, bool]]] = {
    _HTTP_PAYLOAD_TOO_LARGE: (
        _HTTP_PAYLOAD_TOO_LARGE, "payload_too_large", "invalid_request_error",
        "Upstream rejected the request body size", False, False,
    ),
    _HTTP_BAD_REQUEST: (
        _HTTP_BAD_REQUEST, "invalid_request_error", "invalid_request_error",
        "Upstream rejected the request", False, False,
    ),
    _HTTP_UNPROCESSABLE_ENTITY: (
        _HTTP_UNPROCESSABLE_ENTITY, "invalid_request_error", "invalid_request_error",
        "Upstream rejected the request", False, False,
    ),
}


def map_upstream_status(
    status_code: int,
    *,
    detail: str = "",
    retry_after_s: float | None = None,
    extra_secrets: Sequence[str] = (),
) -> GoProErrorMapping:
    """Маппинг HTTP-статуса апстрима в каноническую ошибку шлюза."""
    message = scrub_secrets(detail, extra_secrets)
    if status_code in _AUTH_STATUSES:
        return GoProErrorMapping(
            _HTTP_BAD_GATEWAY, "upstream_auth_failed", "server_error",
            _with_detail("Upstream authorization failed", message), False, True,
        )
    if status_code == _HTTP_TOO_MANY_REQUESTS:
        return GoProErrorMapping(
            _HTTP_TOO_MANY_REQUESTS, "rate_limit_exceeded", "rate_limit_error",
            _with_detail("Upstream rate limit reached", message), True, True, retry_after_s,
        )
    if status_code in _TIMEOUT_STATUSES:
        return GoProErrorMapping(
            _HTTP_GATEWAY_TIMEOUT, "upstream_timeout", "server_error",
            _with_detail("Upstream timed out", message), True, True,
        )
    if status_code in _STATUS_RULES:
        http_code, code, err_type, prefix, retryable, failover = _STATUS_RULES[status_code]
        return GoProErrorMapping(
            http_code, code, err_type, _with_detail(prefix, message), retryable, failover,
        )
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, "upstream_unavailable", "server_error",
        _with_detail(f"Upstream returned HTTP {status_code}", message),
        status_code in _RETRYABLE_STATUSES, True,
    )


def map_transport_failure(
    error: BaseException, *, extra_secrets: Sequence[str] = ()
) -> GoProErrorMapping:
    """Транспортный сбой (таймаут/TLS/сеть) -> 504 либо 502 с очисткой текста."""
    message = scrub_secrets(str(error), extra_secrets)
    if isinstance(error, TimeoutError):
        return GoProErrorMapping(
            _HTTP_GATEWAY_TIMEOUT, "upstream_timeout", "server_error",
            _with_detail("Upstream transport timed out", message),
            retryable=True, failover=True,
        )
    tls_failure = isinstance(error, ssl.SSLError)
    code = "upstream_tls_error" if tls_failure else "upstream_transport_error"
    return GoProErrorMapping(
        _HTTP_BAD_GATEWAY, code, "server_error",
        _with_detail("Upstream transport failed", message),
        retryable=not tls_failure, failover=True,
    )


def presend_transport_error(
    detail: str, *, extra_secrets: Sequence[str] = ()
) -> PreSendTransientError:
    """Сбой до первого байта ответа: фасад обязан переключить маршрут."""
    return PreSendTransientError(scrub_secrets(detail, extra_secrets))


def presend_concurrency_error(
    *, extra_secrets: Sequence[str] = ()
) -> PreSendTransientError:
    """Насыщение семафора до отправки: повторяемый отказ слота (failover)."""
    return presend_transport_error(
        "GoPro concurrency slot unavailable", extra_secrets=extra_secrets
    )


def openai_error_body(mapping: GoProErrorMapping) -> dict[str, object]:
    """Тело ошибки OpenAI (текст уже очищен на этапе маппинга)."""
    error: dict[str, object] = {
        "message": mapping.message,
        "type": mapping.error_type,
        "param": None,
        "code": mapping.code,
    }
    return {"error": error}


def openai_error_sse(mapping: GoProErrorMapping) -> str:
    """SSE-кадр ошибки OpenAI с терминатором потока."""
    payload = json.dumps(openai_error_body(mapping), ensure_ascii=False)
    return "data: " + payload + "\n\n" + "data: [DONE]\n\n"
