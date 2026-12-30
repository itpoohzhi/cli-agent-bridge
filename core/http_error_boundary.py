"""Граница обработки исключений handle_post с типизированной маршрутизацией и санитизацией логов."""

from __future__ import annotations

import contextlib
import logging
import os
import traceback
from collections.abc import Mapping
from typing import Any, Final, cast

from core import resident_identity as _resident_identity
from core.attachment_contract import AttachmentError
from core.log_redaction import redact_log_text
from core.request_id import current_request_id
from core.resident_identity import ResidentRequestError
from core.runtime_env import env_bool, positive_int
from core.sq_http_boundary import (
    SQRequestBoundaryState,
    handle_sq_http_error,
    is_sq_boundary_error,
    sq_request_boundary,
)
from core.stdio_resident.sse_error_bridge import (
    DEFAULT_LOG_MAX_CHARS,
    SSE_ERROR_LOG_MAX_CHARS_ENV,
)
from core.transport_settings import TransportControlError

_LOG = logging.getLogger(__name__)
RESIDENT_HTTP_BOUNDARY_ENV: Final[str] = "BRIDGE_RESIDENT_HTTP_BOUNDARY_ENABLED"


def is_resident_http_boundary_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Возвращает состояние флага HTTP-границы ошибок ResidentRequestError."""
    return env_bool(os.environ if env is None else env, (RESIDENT_HTTP_BOUNDARY_ENV,), False)


def _is_resident_capacity_error(exc: BaseException) -> bool:
    cls: object = getattr(_resident_identity, "ResidentCapacityRequestError", None)
    return isinstance(cls, type) and issubclass(cls, ResidentRequestError) and isinstance(exc, cls)


def resolve_resident_request_error_wire(exc: ResidentRequestError) -> tuple[int, dict[str, object]]:
    """Возвращает (http_status, JSON-тело) для ResidentRequestError."""
    if _is_resident_capacity_error(exc):
        wire_body: object = getattr(exc, "wire_body", None)
        if isinstance(wire_body, Mapping):
            return exc.http_status, dict(cast(Mapping[str, object], wire_body))
    return exc.http_status, {
        "error": {"type": "invalid_request_error", "code": exc.code, "message": str(exc)},
    }


def _record_resident_request_lease_terminal(
    handler: Any, lease: Any, exc: ResidentRequestError
) -> None:
    if lease is None or getattr(handler, "_resident_lease_terminal_recorded", False):
        return
    setattr(handler, "_resident_lease_terminal_recorded", True)
    if exc.http_status == 413:
        discard: object = getattr(lease, "record_discard", None)
        if callable(discard):
            discard(exc.code)
        return
    failure: object = getattr(lease, "record_failure", None)
    if callable(failure):
        failure(exc)


def handle_resident_json_request_error(
    handler: Any, lease: Any, exc: ResidentRequestError, log_fn: Any = None
) -> bool:
    """Отправляет pre-commit JSON-ответ для ResidentRequestError с одним терминалом lease."""
    if not is_resident_http_boundary_enabled() and not _is_resident_capacity_error(exc):
        return False
    state = sq_request_boundary(handler)
    already_sent = (
        bool(getattr(handler, "_headers_already_sent", False))
        or state.phase is not SQRequestBoundaryState.NOT_STARTED
    )
    if already_sent:
        return False
    status, body = resolve_resident_request_error_wire(exc)
    _record_resident_request_lease_terminal(handler, lease, exc)
    if callable(log_fn):
        with contextlib.suppress(Exception):
            safe_msg = _clean_single_line(redact_log_text(str(exc)))[: _error_log_max_chars()]
            log_fn(f"resident_request_error status={status} code={exc.code} err={safe_msg!r}")
    handler._response_status = status
    state.commit()
    state.finish()
    try:
        handler._send(status, body)
    except OSError:
        with contextlib.suppress(Exception):
            _LOG.debug("http_error_boundary_write_failed")
    return True


def _error_log_max_chars() -> int:
    # SSOT бюджета логов ошибок: core/stdio_resident/sse_error_bridge.py
    # (DEFAULT_LOG_MAX_CHARS=160, env BRIDGE_SSE_ERROR_LOG_MAX_CHARS; совпадает с
    # core/defaults.py:BRIDGE_TELEMETRY_MAX_FIELD_LEN=160).
    return positive_int(os.environ, SSE_ERROR_LOG_MAX_CHARS_ENV, DEFAULT_LOG_MAX_CHARS)


def _clean_single_line(raw: object) -> str:
    return str(raw).replace("\r", " ").replace("\n", " ")


def _error_location(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown"
    last = frames[-1]
    return f"{os.path.basename(last.filename)}:{last.lineno}:{last.name}"


def _request_context(handler: Any) -> tuple[str, str]:
    trace: object = getattr(handler, "_trace", None)
    req_id_raw: object = getattr(trace, "request_id", None) or current_request_id.get() or "-"
    req_meta: object = getattr(handler, "_req_meta", None)
    parsed: object = getattr(handler, "_parsed_req", None)
    model_raw: object = None
    if isinstance(req_meta, Mapping):
        model_raw = req_meta.get("model")
    if not model_raw and isinstance(parsed, Mapping):
        model_raw = parsed.get("model")
    req_id = _clean_single_line(req_id_raw)
    model = _clean_single_line(redact_log_text(str(model_raw or "unknown")))
    return req_id, model


def _log_internal_value_error(handler: Any, host: Any, exc: ValueError) -> None:
    """Best-effort диагностический лог: сбой любого sink не должен срывать HTTP-границу."""
    try:
        req_id, model = _request_context(handler)
        location = _error_location(exc)
        # Редактирование секретов выполняется строго до усечения.
        msg = _clean_single_line(redact_log_text(str(exc)))[: _error_log_max_chars()]
        line = (
            f"http_post_internal_value_error req_id={req_id} model={model} "
            f"exc_type={type(exc).__name__} location={location} msg={msg}"
        )
    except Exception:
        return
    with contextlib.suppress(Exception):
        _LOG.error("%s", line)
    with contextlib.suppress(Exception):
        log_fn: object = getattr(host, "_log", None)
        if callable(log_fn):
            log_fn(line)


def handle_post_exception(handler: Any, host: Any, exc: Exception) -> None:
    """Маршрутизирует SQ -> 503, TransportControlError -> 400, прочие ValueError -> 500."""
    if is_sq_boundary_error(exc):
        _ = handle_sq_http_error(handler, exc)
        return
    if isinstance(exc, AttachmentError):
        handler._reject(exc.http_status, exc.code, exc.message)
        return
    if isinstance(exc, TransportControlError):
        handler._reject(400, "invalid_request", "invalid transport controls")
        return
    if isinstance(exc, ResidentRequestError):
        state = sq_request_boundary(handler)
        already_sent = (
            bool(getattr(handler, "_headers_already_sent", False))
            or state.phase is not SQRequestBoundaryState.NOT_STARTED
        )
        if already_sent:
            return
        status, wire = resolve_resident_request_error_wire(exc)
        handler._response_status = status
        state.commit()
        state.finish()
        try:
            handler._send(status, wire)
        except OSError:
            with contextlib.suppress(Exception):
                _LOG.debug("http_error_boundary_write_failed")
        return
    if not isinstance(exc, ValueError):
        raise exc
    handler.close_connection = True
    state = sq_request_boundary(handler)
    already_sent = (
        bool(getattr(handler, "_headers_already_sent", False))
        or state.phase is not SQRequestBoundaryState.NOT_STARTED
    )
    _log_internal_value_error(handler, host, exc)
    if already_sent:
        return
    state.commit()
    state.finish()
    try:
        handler._reject(500, "internal_error", "internal server error")
    except OSError:
        with contextlib.suppress(Exception):
            _LOG.debug("http_error_boundary_write_failed")
