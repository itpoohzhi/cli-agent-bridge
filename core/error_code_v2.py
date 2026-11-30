from __future__ import annotations

import logging
import re
import threading
from types import MappingProxyType
from typing import Any, Final, Mapping

from core.wave2_flags import FLAG_ERROR_CODE_V2, resolved_mode

ERROR_CODE_RE: Final[re.Pattern[str]] = re.compile(r"\A[a-z][a-z0-9_]{2,48}\Z")
_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

_LEGACY_KIND_MAP: Final[Mapping[str, str]] = MappingProxyType(
    {
        "quota": "quota_exhausted", "quota_exhausted": "quota_exhausted",
        "resource_exhausted": "quota_exhausted",
        "gap_detected": "stream_gap_error", "stream_gap": "stream_gap_error",
        "stream_gap_error": "stream_gap_error",
        "auth_error": "invalid_api_key", "authentication_error": "invalid_api_key",
        "unauthorized": "invalid_api_key", "forbidden": "permission_denied",
        "permission_error": "permission_denied", "not_found": "model_not_found",
        "overloaded": "server_overloaded", "overloaded_error": "server_overloaded",
        "rate_limit": "rate_limit_exceeded", "rate_limit_error": "rate_limit_exceeded",
        "timeout": "upstream_timeout", "timeout_error": "upstream_timeout",
        "proxy_error": "upstream_unavailable", "agy_error": "upstream_unavailable",
        "upstream_error": "upstream_unavailable", "payload_too_large": "prompt_too_large",
        "context_overflow": "context_length_exceeded",
        "invalid_request_error": "invalid_request",
        "contract_violation": "contract_violation",
        "spi_v2_contract_violation": "spi_v2_contract_violation",
        "turn_in_flight": "turn_in_flight",
    }
)
_STATUS_CODE_MAP: Final[Mapping[int, str]] = MappingProxyType(
    {
        400: "invalid_request", 401: "invalid_api_key", 403: "permission_denied",
        404: "model_not_found", 409: "turn_in_flight", 410: "stream_gap_error",
        413: "prompt_too_large", 429: "rate_limit_exceeded",
        502: "upstream_unavailable", 503: "server_overloaded", 504: "upstream_timeout",
    }
)


class ErrorCodeMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.rejected_total = 0
        self.divergence_total = 0

    def record_rejected(self) -> None:
        with self._lock:
            self.rejected_total += 1

    def record_divergence(self) -> None:
        with self._lock:
            self.divergence_total += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "rejected_total": self.rejected_total,
                "divergence_total": self.divergence_total,
            }

    def reset(self) -> None:
        with self._lock:
            self.rejected_total = 0
            self.divergence_total = 0


_METRICS: Final[ErrorCodeMetrics] = ErrorCodeMetrics()


def get_metrics() -> ErrorCodeMetrics:
    return _METRICS


def _status_fallback(status: int) -> str:
    return "internal_error" if int(status) >= 500 else "invalid_request"


def sanitize_log_token(val: object, *, max_len: int = 64) -> str:
    text = str(val)
    cleaned = "".join(
        char if 0x20 <= ord(char) <= 0x7E else "_" for char in text
    )
    return cleaned[:max_len] or "<invalid>"


def _reject(status: int, *, use_status_map: bool = False) -> str:
    get_metrics().record_rejected()
    if use_status_map:
        return _STATUS_CODE_MAP.get(int(status), _status_fallback(status))
    return _status_fallback(status)


def _has_forbidden_chars(value: str) -> bool:
    return not value.isascii() or any(
        ord(char) < 0x20 or ord(char) == 0x7F for char in value
    )


def _code_from_string(status: int, kind: str) -> str:
    if _has_forbidden_chars(kind) or " " in kind.strip():
        return _reject(status)
    norm = kind.strip().lower().replace("-", "_").replace(" ", "_")
    candidate = _LEGACY_KIND_MAP.get(norm)
    if candidate is not None and ERROR_CODE_RE.fullmatch(candidate):
        return candidate
    if ERROR_CODE_RE.fullmatch(norm):
        return norm
    return _reject(status)


def v2_code_for(status: int, kind: object) -> str:
    if isinstance(kind, str):
        result = _code_from_string(status, kind)
    elif isinstance(kind, int) and not isinstance(kind, bool):
        result = (
            _STATUS_CODE_MAP.get(kind)
            or _STATUS_CODE_MAP.get(int(status))
            or _status_fallback(status)
        )
    elif kind is None:
        result = _reject(status, use_status_map=True)
    else:
        result = _reject(status)
    if not ERROR_CODE_RE.fullmatch(result):
        result = _status_fallback(status)
    return result


def _record_divergence(status: int, legacy: object, v2: str) -> None:
    get_metrics().record_divergence()
    _LOGGER.info(
        "error_code_divergence legacy=%s v2=%s status=%d",
        sanitize_log_token(legacy), v2, int(status),
    )


def _extract_error_source(err: Mapping[str, Any]) -> tuple[object, object]:
    raw_code = err.get("code")
    raw_type = err.get("type")
    if isinstance(raw_code, str) and raw_code.strip():
        return raw_code, raw_code
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_code, raw_type
    return raw_code, raw_code


def rewrite_error_payload(
    status: int, payload: dict[str, Any]
) -> dict[str, Any]:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return payload
    if status < 400 or not isinstance(payload, dict):
        return payload
    err = payload.get("error")
    if not isinstance(err, dict):
        return payload
    raw_code, source = _extract_error_source(err)
    v2 = v2_code_for(status, source)
    if mode == "shadow":
        if raw_code != v2:
            _record_divergence(status, raw_code, v2)
        return payload
    return {**payload, "error": {**err, "code": v2}} if mode == "enforce" else payload


def reject_code(status: int, reason: str, legacy_code: str | int) -> str | int:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return legacy_code
    v2 = v2_code_for(status, reason)
    if mode == "shadow":
        if legacy_code != v2:
            _record_divergence(status, legacy_code, v2)
        return legacy_code
    return v2


def event_code(status: int, kind: str) -> str:
    mode = resolved_mode(FLAG_ERROR_CODE_V2)
    if mode == "off":
        return kind
    v2 = v2_code_for(status, kind)
    if mode == "shadow":
        if kind != v2:
            _record_divergence(status, kind, v2)
        return kind
    return v2
