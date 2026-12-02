"""Однострочный безопасный журнал отказов 503 до запуска драйвера."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from typing import Any, Final

from core.log_redaction import redact_log_text
from core.request_id import sanitize_trace_id as _sanitize_trace_id

PRE_DISPATCH_503_LOG_ENABLED: Final[str] = "PRE_DISPATCH_503_LOG_ENABLED"
REASON_SHORT_MAP: Final[dict[str, str]] = {
    "zero_canon_unsupported_by_driver": "zc_driver_unsup",
    "model_limit_blocked": "model_limit_blocked",
    "model_penalized": "model_penalized",
    "muse_usage_exhausted": "muse_usage_exhausted",
    "launcher_unavailable": "launcher_unavailable",
    "route_unavailable": "route_unavailable",
    "server_overloaded": "server_overloaded",
    "overloaded": "overloaded",
    "resilience": "resilience",
    "body_budget_exhausted": "body_budget_exhausted",
    "draining": "draining",
}
_REASON_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_]+")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "off", "no"})
_DEFAULT_REASON: Final[str] = "overloaded"


def short_reason_code(raw: str | None) -> str:
    """Нормализовать причину и детерминированно уложить её в 23 символа."""
    normalized = _REASON_CHARS_RE.sub("_", (raw or "").strip().lower()).strip("_")
    code = REASON_SHORT_MAP.get(normalized or _DEFAULT_REASON, normalized)
    if not code:
        return _DEFAULT_REASON
    if len(code) < 24:
        return code
    digest = hashlib.blake2s(code.encode("utf-8"), digest_size=4).hexdigest()
    return f"{code[:14]}_{digest}"


def is_pre_dispatch_503_log_enabled(env: Mapping[str, str] | None) -> bool:
    """Флаг включён по умолчанию; `env=None` означает отсутствие переопределения."""
    raw = "" if env is None else env.get(PRE_DISPATCH_503_LOG_ENABLED, "")
    return raw.strip().lower() not in _FALSE_VALUES


def extract_503_reason(payload: Mapping[str, Any] | None) -> str:
    """Взять строковый `error.type`, затем `error.code`, иначе общий код."""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    if isinstance(error, Mapping):
        for field in ("type", "code"):
            value = error.get(field)
            if value is not None and str(value).strip():
                return str(value)
    return _DEFAULT_REASON


def _single_token(value: object, fallback: str) -> str:
    """Убрать все пробельные символы, исключив инъекцию полей и строк."""
    cleaned = _WHITESPACE_RE.sub("", value) if isinstance(value, str) else ""
    return cleaned or fallback


def format_pre_dispatch_503(
    request_id: str | None,
    model: str | None,
    reason: str | None,
    source: str,
    *,
    redact_fn: Callable[[str], str] | None = None,
) -> str:
    """Сформировать одну строку и применить единый конвейер редактирования."""
    trace_id = _sanitize_trace_id(request_id) or "-"
    safe_model = _single_token(model, "unknown")
    safe_source = _single_token(source, "unknown")
    line = (
        f"pre_dispatch_503 status=503 request_id={trace_id} model={safe_model} "
        f"reason={short_reason_code(reason)} source={safe_source}"
    )
    redact = redact_log_text if redact_fn is None else redact_fn
    return redact(line)


def build_pre_dispatch_503_line(
    handler_ctx: Mapping[str, Any],
    payload: Mapping[str, Any] | None,
    *,
    env: Mapping[str, str] | None = None,
    resolve_model: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> str | None:
    """Построить журнальную строку, если диагностический флаг не выключен."""
    if not is_pre_dispatch_503_log_enabled(env):
        return None
    raw_model = resolve_model(handler_ctx) if resolve_model else handler_ctx.get("model")
    request_id = handler_ctx.get("request_id")
    source = _single_token(handler_ctx.get("source"), "pre_dispatch")
    return format_pre_dispatch_503(
        request_id if isinstance(request_id, str) else None,
        raw_model if isinstance(raw_model, str) else None,
        extract_503_reason(payload),
        source,
    )
