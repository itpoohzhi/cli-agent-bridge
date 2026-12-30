"""Прекоммит-отказ резидентных CLI-ходов: чистые предикаты и тонкие хелперы без привязки к вендору."""

from __future__ import annotations

import inspect
import json
import os
import re
import zlib
from collections.abc import Callable, Mapping
from typing import Final, Protocol, cast

from core.attempt_attribution import AttemptAttribution, build_attribution
from core.context_overflow_wire import OVERFLOW_ERROR_CODE
from core.refusal_log import emit_safe_log, format_precommit_refusal_line
from core.route_attempts import RouteRefusal
from core.runtime_env import env_bool
from core.stdio_resident.resident_poll_slice import effective_pre_header_keepalive_enabled
from core.stdio_resident.sse_error_bridge import sanitize_log_text
from core.stdio_resident.turn_error_sse import ResidentTurnError
from core.terminal_outcome_v2 import (
    OperationPhase,
    TerminalOutcomeCode,
    TerminalOutcomeRecord,
    is_failover_allowed_phase,
    resolve_outcome,
)

_JSON_HEADERS: tuple[tuple[str, str], ...] = (("Content-Type", "application/json"),)
PRECOMMIT_CODE_LOG_ENV: Final[str] = "BRIDGE_RESIDENT_PRECOMMIT_CODE_LOG_ENABLED"
SINGLE_ROUTE_KEEPALIVE_ENV: Final[str] = "BRIDGE_RESIDENT_SINGLE_ROUTE_KEEPALIVE_ENABLED"
DRAIN_REFUSAL_ENV: Final[str] = "BRIDGE_RESIDENT_DRAIN_REFUSAL_ENABLED"
_DRAIN_BODY: Final[bytes] = b'{"error":{"type":"service_unavailable","code":"bridge_draining","message":"bridge is draining"}}'
_SAFE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_]{1,64}$")


class _FailureLease(Protocol):
    def record_failure(self, exc: BaseException) -> None: ...


class _JsonHandler(Protocol):
    def _send(self, code: int, payload: dict[str, object], /) -> None: ...


class _JsonHandlerWithHeaders(Protocol):
    def _send(
        self,
        code: int,
        payload: dict[str, object],
        /,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None: ...


def _safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if "\r" not in k and "\n" not in k and "\r" not in v and "\n" not in v and k.lower() != "content-length"
    }


def _supports_extra_headers(send_fn: object) -> bool:
    if not callable(send_fn):
        return False
    try:
        params = inspect.signature(send_fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "extra_headers" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def send_json_with_headers(
    handler: object, status: int, body: dict[str, object], headers: Mapping[str, str] | None = None
) -> None:
    clean = _safe_headers(headers or {})
    if not clean or not _supports_extra_headers(getattr(handler, "_send", None)):
        cast(_JsonHandler, handler)._send(status, body)  # pyright: ignore[reportPrivateUsage]
        return
    cast(_JsonHandlerWithHeaders, handler)._send(status, body, extra_headers=clean)  # pyright: ignore[reportPrivateUsage]


def get_ledger_phase(handler: object) -> OperationPhase | str | None:
    """Возвращает фазу операции с приоритетом значения обработчика."""
    phase: object = getattr(handler, "_op_ledger_phase", None)
    if phase is None:
        attempt: object = getattr(handler, "_transport_attempt", None)
        phase = getattr(attempt, "ledger_phase", None)
    if phase is None or isinstance(phase, (OperationPhase, str)):
        return phase
    return str(phase)


def is_precommit(handler: object, live_sent: int = 0) -> bool:
    """Проверяет фазу операции и возможность смены маршрута до фиксации ответа."""
    if type(live_sent) is not int or live_sent != 0:
        return False
    attempt: object = getattr(handler, "_transport_attempt", None)
    if attempt is None:
        return False
    if not is_failover_allowed_phase(get_ledger_phase(handler)):
        return False
    scope = getattr(handler, "_request_retry_scope", None)
    if scope is not None:
        return not scope.content_committed and (not scope.headers_committed or scope.flags.retry_after_keepalive_headers_enabled)
    if bool(getattr(handler, "_headers_already_sent", False)):
        return False
    state: object = getattr(attempt, "state", None)
    return not bool(getattr(state, "committed", False))


def build_post_reserved_outcome(handler: object, exc: ResidentTurnError) -> TerminalOutcomeRecord | None:
    """Формирует исход ошибки для фазы, запрещающей смену маршрута."""
    phase = get_ledger_phase(handler)
    if is_failover_allowed_phase(phase):
        return None
    op_id = str(getattr(handler, "_operation_id", "") or "")
    code = (
        TerminalOutcomeCode.TURN_FAILED
        if phase in (OperationPhase.TERMINAL, "TERMINAL")
        else TerminalOutcomeCode.SUBMISSION_UNKNOWN
    )
    detail = sanitize_log_text(exc.response.message, extra_code=exc.response.code)
    return resolve_outcome(code, operation_id=op_id, detail=detail)


def persist_post_reserved_outcome(handler: object, outcome: TerminalOutcomeRecord) -> bool:
    """Фиксирует пост-RESERVED исход в sink или ledger обработчика."""
    if not outcome.operation_id:
        return False
    if callable(sink := getattr(handler, "_op_ledger_sink", None)):
        return bool(sink(outcome))
    ledger: object = getattr(handler, "_op_ledger_v2", None)
    if outcome.code is TerminalOutcomeCode.SUBMISSION_UNKNOWN:
        mark_unknown: object = getattr(ledger, "mark_submission_unknown", None)
        if callable(mark_unknown):
            return bool(mark_unknown(outcome.operation_id))
    mark_terminal: object = getattr(ledger, "mark_terminal", None)
    return bool(mark_terminal(outcome.operation_id, outcome.code)) if callable(mark_terminal) else False


def cli_resident_refusal(exc: ResidentTurnError) -> RouteRefusal:
    """Преобразует ResidentTurnError в RouteRefusal для роутера попыток."""
    raw_status: object = getattr(exc, "status", 502)
    status_code = (
        int(raw_status)
        if isinstance(raw_status, int) and not isinstance(raw_status, bool) and raw_status >= 400
        else 502
    )
    raw_body: object = exc.response.body
    if isinstance(raw_body, bytes):
        response_body = raw_body
    elif isinstance(raw_body, str):
        response_body = raw_body.encode("utf-8")
    else:
        response_body = json.dumps(raw_body, ensure_ascii=False, default=str).encode("utf-8")
    extra = tuple((k, v) for k, v in _safe_headers(exc.response.headers).items() if k.lower() != "content-type")
    refusal = RouteRefusal(status_code=status_code, response_headers=(*_JSON_HEADERS, *extra), response_body=response_body)
    refusal.local_trusted = True  # pyright: ignore[reportAttributeAccessIssue]
    refusal.error_code = exc.response.code  # pyright: ignore[reportAttributeAccessIssue]
    refusal.retry_after = exc.response.headers.get("Retry-After")  # pyright: ignore[reportAttributeAccessIssue]
    return refusal


def _is_single_route(ctx: Mapping[str, object]) -> bool:
    routes = ctx.get("routes")
    if isinstance(routes, (list, tuple, set, frozenset)):
        return len(routes) == 1
    return ctx.get("route_count") == 1


def pre_header_keepalive_allowed(
    ctx: Mapping[str, object], *, environ: Mapping[str, str] | None = None
) -> bool:
    if ctx is not None and bool(ctx.get("attached_existing")):
        return False
    return effective_pre_header_keepalive_enabled(environ)


def should_defer_sse_headers(
    handler: object, ctx: Mapping[str, object], *, environ: Mapping[str, str] | None = None
) -> bool:
    if bool(ctx.get("attached_existing")):
        return False
    if not is_precommit(handler, live_sent=0):
        return False
    env = os.environ if environ is None else environ
    if _is_single_route(ctx) and env_bool(env, (SINGLE_ROUTE_KEEPALIVE_ENV,), False):
        return False
    return True


def check_precommit_drain_refusal(
    *, draining: bool = False, request_id: str | None = None, environ: Mapping[str, str] | None = None
) -> None:
    if not draining:
        return
    env = os.environ if environ is None else environ
    if not env_bool(env, (DRAIN_REFUSAL_ENV,), False):
        return
    retry_after = 1 + (zlib.crc32((request_id or "").encode("utf-8")) % 5)
    raise RouteRefusal(
        status_code=503,
        response_headers=(*_JSON_HEADERS, ("Retry-After", str(retry_after))),
        response_body=_DRAIN_BODY,
    )


def _log_precommit_refusal(
    exc: ResidentTurnError,
    log_fn: Callable[..., object] | None,
    *,
    environ: Mapping[str, str] | None = None,
    handler: object | None = None,
    attribution: AttemptAttribution | None = None,
) -> None:
    if log_fn is None or not env_bool(os.environ if environ is None else environ, (PRECOMMIT_CODE_LOG_ENV,), True):
        return
    if attribution is None and handler is not None:
        attribution = build_attribution(
            backend=getattr(handler, "_telemetry_backend", None) or getattr(handler, "_backend_id", None),
            model=getattr(handler, "_telemetry_model", None) or getattr(handler, "_model_id", None),
            request_id=getattr(handler, "_request_id", None),
            slot_ref=getattr(handler, "_slot_ref", None),
        )
    raw_code = exc.response.code or ""
    body = exc.response.body
    line = format_precommit_refusal_line(
        status=exc.status,
        code=raw_code if _SAFE_CODE_RE.fullmatch(raw_code) else "unknown",
        exc_class=type(exc.__cause__ if exc.__cause__ is not None else exc).__name__,
        raw_reason=exc.response.message or "",
        attribution=attribution,
        extra_body=body.decode(errors="replace") if isinstance(body, bytes) else body if isinstance(body, str) else "",
        environ=environ,
    )
    emit_safe_log(log_fn, line)


def _record_resident_outcome(lease: _FailureLease, exc: ResidentTurnError) -> None:
    if exc.response.code != OVERFLOW_ERROR_CODE:
        lease.record_failure(exc)
    elif callable(discard := getattr(lease, "record_discard", None)):
        discard(OVERFLOW_ERROR_CODE)


def handle_json_resident_error(
    handler: _JsonHandler,
    lease: _FailureLease,
    exc: ResidentTurnError,
    log_fn: Callable[[str], None],
) -> None:
    if is_precommit(handler, live_sent=0):
        _log_precommit_refusal(exc, log_fn, handler=handler)
        _record_resident_outcome(lease, exc)
        raise cli_resident_refusal(exc) from exc
    post_outcome = build_post_reserved_outcome(handler, exc)
    if post_outcome is not None:
        log_fn(f"json_resident_error status={post_outcome.http_status} outcome={post_outcome.code.value}")
        _record_resident_outcome(lease, exc)
        has_store = (
            callable(getattr(handler, "_op_ledger_sink", None))
            or getattr(handler, "_op_ledger_v2", None) is not None
        )
        persisted = persist_post_reserved_outcome(handler, post_outcome)
        if has_store and not persisted:
            log_fn(
                f"json_resident_error_persist_failed outcome={post_outcome.code.value} "
                f"op={post_outcome.operation_id}"
            )
            post_outcome = resolve_outcome(
                TerminalOutcomeCode.SUBMISSION_UNKNOWN, operation_id=post_outcome.operation_id, detail="persist_failed"
            )
        send_json_with_headers(
            handler,
            post_outcome.http_status,
            post_outcome.to_wire_dict(),
            {**exc.response.headers, **post_outcome.headers_dict()},
        )
        return
    safe_err = sanitize_log_text(exc.response.message, extra_code=exc.response.code)
    log_fn(f"json_resident_error status={exc.status} code={exc.response.code} err={safe_err!r}")
    _record_resident_outcome(lease, exc)
    send_json_with_headers(handler, exc.status, exc.response.body, exc.response.headers)


def maybe_raise_sse_precommit_refusal(
    handler: object,
    lease: _FailureLease,
    exc: BaseException,
    live_sent: int,
    log_fn: Callable[[str], None] | None = None,
) -> None:
    """Поднимает отказ для смены маршрута только до фазы RESERVED."""
    if isinstance(exc, ResidentTurnError) and is_precommit(handler, live_sent=live_sent):
        if log_fn is None and callable(handler_log := getattr(handler, "log_message", None)):
            def _emit(msg: str) -> None:
                emit_safe_log(handler_log, msg)

            log_fn = _emit
        _log_precommit_refusal(exc, log_fn, handler=handler)
        _record_resident_outcome(lease, exc)
        raise cli_resident_refusal(exc) from exc
