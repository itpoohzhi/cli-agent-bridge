"""Translate transport failures into explicit attempt outcomes, never local retries."""

from __future__ import annotations

from typing import Any
from core.refusal_error_view import extract_refusal_error_view
from core.request_retry_orchestrator import RetryFailure
from core.route_attempts import parse_upstream_error
from core.v2_attempt import DeliveryState
from core.passthrough_sliding_window import SlidingDeadline


def bind_scoped_deadline(sink: Any, slide: SlidingDeadline) -> SlidingDeadline:
    scope = getattr(sink, "scope", None)
    if scope is None:
        return slide
    if scope.activity_window is None:
        scope.activity_window = slide
    return scope.activity_window


def raise_scoped_open_error(runtime: Any, error: BaseException) -> None:
    if getattr(runtime.exchange.sink, "scope", None) is None:
        return
    kind = "presend" if runtime.delivery is DeliveryState.NOT_SENT else "maybe_sent"
    raise RetryFailure(
        kind, 504 if runtime._is_timeout_error(error) else 502
    ) from error


def raise_scoped_refusal(sink: Any, refusal: Any, status: int, body: bytes) -> None:
    if getattr(sink, "scope", None) is None or not getattr(
        sink, "accepts_presend_errors", False
    ):
        return
    code = parse_upstream_error(body)[0]
    if (
        status == 502
        and code
        in (
            "",
            "bad_gateway",
            "proxy_connect_failed",
            "upstream_unavailable",
            "upstream_stream_error",
        )
        and not getattr(refusal, "local_trusted", False)
    ):
        setattr(refusal, "error_code", "upstream_http_502")
    if status == 502:
        # Доказанный pre-commit 502 (`agy-bridge`, loopback, 0 доставленных байт) -> presend
        # в `request_retry_orchestrator.failure_kind`; подделать доверие внешний провайдер не может.
        setattr(
            refusal,
            "precommit_proven",
            extract_refusal_error_view(refusal).precommit_proven,
        )
    raise refusal
