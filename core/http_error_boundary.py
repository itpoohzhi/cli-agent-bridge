"""Граница обработки исключений handle_post с типизированной маршрутизацией и санитизацией логов."""

from __future__ import annotations

import logging
import os
import traceback
from collections.abc import Mapping
from typing import Any, Final

from core.log_redaction import redact_log_text
from core.request_id import current_request_id
from core.sq_http_boundary import (
    SQRequestBoundaryState,
    handle_sq_http_error,
    is_sq_boundary_error,
    sq_request_boundary,
)
from core.transport_settings import TransportControlError

_LOG = logging.getLogger(__name__)
_MAX_ERROR_LOG_CHARS: Final[int] = 160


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
    req_id, model = _request_context(handler)
    location = _error_location(exc)
    # Редактирование секретов выполняется строго до усечения.
    msg = _clean_single_line(redact_log_text(str(exc)))[:_MAX_ERROR_LOG_CHARS]
    line = (
        f"http_post_internal_value_error req_id={req_id} model={model} "
        f"exc_type={type(exc).__name__} location={location} msg={msg}"
    )
    _LOG.error("%s", line)
    log_fn: object = getattr(host, "_log", None)
    if callable(log_fn):
        log_fn(line)


def handle_post_exception(handler: Any, host: Any, exc: Exception) -> None:
    """Маршрутизирует SQ -> 503, TransportControlError -> 400, прочие ValueError -> 500."""
    if is_sq_boundary_error(exc):
        _ = handle_sq_http_error(handler, exc)
        return
    if isinstance(exc, TransportControlError):
        handler._reject(400, "invalid_request", "invalid transport controls")
        return
    if not isinstance(exc, ValueError):
        raise exc
    _log_internal_value_error(handler, host, exc)
    state = sq_request_boundary(handler)
    already_sent = (
        bool(getattr(handler, "_headers_already_sent", False))
        or state.phase is not SQRequestBoundaryState.NOT_STARTED
    )
    handler.close_connection = True
    if already_sent:
        return
    state.commit()
    state.finish()
    try:
        handler._reject(500, "internal_error", "internal server error")
    except OSError:
        _LOG.debug("http_error_boundary_write_failed")
