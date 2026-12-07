"""Shared transport-to-health boundary for refusals."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from core.local_backpressure import (
    build_local_backpressure_refusal,
    is_local_backpressure_reason,
    is_trusted_local_backpressure,
)
from core.quarantine_outcome import refusal_view
from core.quarantine_v2_config import classify_bridge_reason
from core.refusal_error_view import extract_refusal_error_view, is_loopback_base_url
from core.route_attempts import RouteRefusal


def canonical_local_refusal(error: RouteRefusal) -> RouteRefusal:
    view = extract_refusal_error_view(error)
    if not is_trusted_local_backpressure(view) or (view.status_code == 503 and view.error_code == "admission_backpressure"):
        return error
    result = type(error)(*build_local_backpressure_refusal(view.error_code, view.retry_after_s))
    result.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    result.error_code = "admission_backpressure"  # pyright: ignore[reportAttributeAccessIssue]
    result.retry_after = dict(result.response_headers)["Retry-After"]  # pyright: ignore[reportAttributeAccessIssue]
    return result


def is_canonical_local_refusal(error: RouteRefusal) -> bool:
    view = extract_refusal_error_view(error)
    return view.local_trusted and view.status_code == 503 and view.error_code == "admission_backpressure"


def transport_refusal(error: RouteRefusal, base_url: str | None) -> RouteRefusal:
    error.local_trusted = is_loopback_base_url(base_url)  # pyright: ignore[reportAttributeAccessIssue]
    return canonical_local_refusal(error)


def quarantine_refusal_view(error: object, error_type: str = "") -> SimpleNamespace:
    view = extract_refusal_error_view(error)
    reason = error_type or view.error_code
    if is_trusted_local_backpressure(view):
        reason = "admission_backpressure"
    elif is_local_backpressure_reason(reason) or is_local_backpressure_reason(view.error_message):
        reason = f"http_{view.status_code}"
    if not error_type and not 200 <= view.status_code < 300 and classify_bridge_reason(reason) == "UNKNOWN":
        reason = f"http_{view.status_code}"
    return refusal_view(view.status_code, view.retry_after_s, reason)


def emit_local_refusal(error: RouteRefusal, sink: Any) -> bool:
    view = extract_refusal_error_view(error)
    if view.error_code != "admission_backpressure" or not is_trusted_local_backpressure(view):
        return False
    headers = [h for h in error.response_headers if h[0].lower() != "content-length"]
    headers.append(("Content-Length", str(len(error.response_body))))
    sink.start(error.status_code, headers)
    sink.write(error.response_body)
    return True


def quarantine_sink_view(sink: Any, reason: str) -> SimpleNamespace:
    return quarantine_refusal_view(SimpleNamespace(
        status_code=sink.status, response_headers=getattr(sink, "response_headers", ()),
        error_code=reason, local_trusted=getattr(sink, "local_trusted", False),
    ))
