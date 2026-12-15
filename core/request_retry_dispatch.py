'''Композиция включённого владельца повторов запроса; устаревший путь остаётся отдельным.'''
from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields, replace
from typing import Any

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.log_redaction import redact_log_text
from core.quota_classifier import QuotaRules
from core.refusal_error_view import MAX_REFUSAL_ERROR_WIRE_BYTES, extract_refusal_error_view
from core.request_retry_orchestrator import RequestRetryOrchestrator
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope, _CURRENT
from core.resilience import ResilienceFlags, RetryPolicy
from core.retry_control import MAX_TOTAL_ATTEMPTS_LIMIT, RouteCandidate
from core.route_attempts import AttemptPhase, RouteAttempt, RouteRefusal
from core.route_cb import resolve_provider
from core.route_cb_guard import CBAttemptGuard, acquire_cb_guard, get_route_cb
from core.route_failure_telemetry import ALL_ROUTES_OPEN_BODY, emit_route_failure, finalize_routes_exit
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import PreSendTransientError, RouteSpec
from core.stream_framing import format_stream_error_sse


def run_routes_if_enabled(
    route: Any,
    routes: Sequence[RouteSpec],
    seed: str,
    policy: Any,
    ports: Any,
) -> bool:
    if not RequestRetryFlags.read().request_retry_orchestrator_enabled:
        return False
    from core.routing_contract import ROUTING_ALGORITHM
    from core.transport_routing import route_order

    model = {
        **route.model,
        'routing': {
            'enabled': True,
            'algorithm': ROUTING_ALGORITHM,
            **route.model['routing'],
        },
    }
    order = tuple(
        route_order(
            route.model_id,
            model,
            seed,
            getattr(route.handler._trace, 'subagent_id', None),
            routes,
        )
    )
    run_request(route, routes, ports=ports, order=order, policy=policy)
    return True


def run_single_if_enabled(route: Any, routing: Any, ports: Any) -> bool:
    if not RequestRetryFlags.read().request_retry_orchestrator_enabled:
        return False
    run_single(route, routing, ports)
    return True


def run_single(route: Any, routing: Any, ports: Any) -> None:
    from core.provider_route_scope import dispatch_scoped_single

    def dispatch(selected: Any, _wire: Any) -> None:
        spec = RouteSpec(
            str(selected.model['backend']),
            str(selected.model['backend']),
            100,
            0,
            params=selected.model.get('params') or {},
        )
        run_request(selected, (spec,), ports=ports)

    # Сопоставление effort выполняется в _attempt; подготовка здесь применила бы его дважды.
    dispatch_scoped_single(route, routing, lambda r, _a, b: (r, b), ports.prepare_post_body, dispatch)


def _config() -> RetryBudgetConfig:
    defaults = RetryBudgetConfig()
    values = {
        f.name: type(getattr(defaults, f.name))(
            os.environ.get('BRIDGE_TRANSPORT_' + f.name.upper(), getattr(defaults, f.name))
        )
        for f in fields(defaults)
    }
    return replace(
        RetryBudgetConfig(**values),
        max_attempts=min(values['max_attempts'], MAX_TOTAL_ATTEMPTS_LIMIT),
    )


def _key_failover(ports: Any, route: Any, source: str, target: str, error: BaseException) -> bool:
    from core.error_taxonomy import classify_upstream_error
    from core.replay_policy import quota_failover_eligibility
    from core.route_attempts import parse_upstream_error

    if not isinstance(error, RouteRefusal) or error.status_code not in (401, 403, 429):
        return False
    current, next_route = ports._route_failover(route, source), ports._route_failover(route, target)
    if not current.matches(error.status_code, error.response_body):
        return False
    code, message = parse_upstream_error(error.response_body)
    if error.status_code == 429 or classify_upstream_error(f'{code} {message}').category == 'QUOTA':
        return quota_failover_eligibility(
            current.quota_group,
            (next_route.quota_group,),
            current.quota_failover_opt_in,
        ).eligible
    return source != target


def _retry_after_seconds(raw: Any) -> int:
    '''Дробные секунды округляем вверх; `None`/нечисло/NaN/inf -> 1.'''
    try:
        return max(1, math.ceil(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return 1


def _blocked_refusal(guard: CBAttemptGuard, now: float) -> RouteRefusal:
    if guard.quota_refusal is not None:
        return guard.quota_refusal
    headers = (('Content-Type', 'application/json'),)
    retry_after = None
    if guard.route_cb is not None:
        # Защитное ограничение: гонка истечения cooldown не должна давать `Retry-After: 0`.
        retry_after = str(_retry_after_seconds(guard.route_cb.retry_after_s((guard.key,), now)))
        headers += (('Retry-After', retry_after),)
    error = RouteRefusal(503, headers, ALL_ROUTES_OPEN_BODY)
    error.error_code = 'all_routes_open'  # pyright: ignore[reportAttributeAccessIssue]
    error.retry_after = retry_after  # pyright: ignore[reportAttributeAccessIssue]
    return error


def _execute(
    route: Any,
    spec: Any,
    body: Any,
    runtime: RequestRetryOrchestrator,
    policy: Any,
    ports: Any,
    route_count: int,
) -> None:
    if policy is not None and not ports._eligible(route, spec, policy):
        raise RouteRefusal(503)
    now = time.monotonic()
    candidate = RouteCandidate(
        spec.backend,
        route.model_id,
        spec.backend,
        ports._credential_scope(route, spec),
        f'{route.model_id}:{ports._effort(route)}',
    )
    guard = acquire_cb_guard(
        get_route_cb(ports._RUNTIME),
        candidate,
        (resolve_provider(route, spec), route.model_id, spec.backend),
        now,
        route_count,
    )
    if guard.blocked:
        raise _blocked_refusal(guard, now)
    budget = min(runtime.attempt_timeout_s, runtime.deadline - now)
    attempt = RouteAttempt(budget, now + budget, time.monotonic)
    attempt.advance(AttemptPhase.CONNECTING)
    try:
        ports._attempt(route, spec, body, attempt)
        guard.succeed(time.monotonic())
    except BaseException as error:
        defer = runtime.should_defer_failure(error)
        runtime.deferred_error = error if defer else None
        if not defer:
            if isinstance(error, RouteRefusal):
                guard.record_error(
                    error,
                    route.host,
                    ports._route_failover(route, spec.backend),
                    QuotaRules.from_config(),
                )
            else:
                guard.record_exception(error)
        ports.note_attempt_error(route, spec.backend, error)
        raise
    finally:
        plan = getattr(route.handler, '_exec_plan', None)
        lease = getattr(route.handler, '_exec_lease', None)
        runtime.scope.possible_effect_reached |= bool(getattr(lease, 'possible_effect_reached', False))
        if plan is not None:
            runtime.scope.execution_mode = str(plan.execution_mode)
            runtime.tools_safe &= plan.execution_mode != 'server'
        guard.release()


def _record_final_failure(
    route: Any,
    spec: Any,
    error: BaseException,
    ports: Any,
    route_count: int,
) -> None:
    """Record route CB/quota state only after retry rotation is exhausted."""
    now = time.monotonic()
    candidate = RouteCandidate(
        spec.backend,
        route.model_id,
        spec.backend,
        ports._credential_scope(route, spec),
        f'{route.model_id}:{ports._effort(route)}',
    )
    guard = acquire_cb_guard(
        get_route_cb(ports._RUNTIME),
        candidate,
        (resolve_provider(route, spec), route.model_id, spec.backend),
        now,
        route_count,
    )
    if guard.blocked:
        guard.release()
        return
    try:
        if isinstance(error, RouteRefusal):
            guard.record_error(
                error,
                route.host,
                ports._route_failover(route, spec.backend),
                QuotaRules.from_config(),
            )
        else:
            guard.record_exception(error)
    finally:
        guard.release()


def _emit_committed_stream_error(route: Any, error: BaseException) -> None:
    if isinstance(error, RouteRefusal):
        view = extract_refusal_error_view(error)
        msg = view.error_message or (str(error) if not view.error_code else view.error_code)
        code = view.error_code or 'route_refused'
        err_type = view.error_type or view.error_code or 'stream_error'
    else:
        code, err_type = str(getattr(error, 'kind', '') or 'presend'), 'stream_error'
        raw_msg = redact_log_text(str(error)).strip()
        msg = raw_msg.encode('utf-8')[:MAX_REFUSAL_ERROR_WIRE_BYTES].decode('utf-8', errors='ignore') or code
    route.handler._emit(
        format_stream_error_sse(
            msg,
            model=route.model_id,
            code=code,
            error_type=err_type,
        )
    )


@dataclass(frozen=True)
class _RetrySetup:
    route: Any
    scope: RequestRetryScope
    flags: RequestRetryFlags
    config: RetryBudgetConfig
    tools_safe: bool


def _request_scope(route: Any, flags: RequestRetryFlags, ports: Any) -> tuple[RequestRetryScope, bool]:
    scope = RequestRetryScope(flags, route.handler.path, route.model_id, ports._effort(route))
    request = {**route.request, 'exec_plan': getattr(route.handler, '_exec_plan', None)}
    exec_request = getattr(route.handler, '_exec_request', None)
    pinned = getattr(exec_request, 'requested_profile', None) if exec_request else None
    return scope, scope.tools_safe(request) and not bool(pinned)


def _build_runtime(
    setup: _RetrySetup,
    ports: Any,
    record_final_failure: Callable[[str, BaseException], None] | None = None,
) -> tuple[RequestRetryOrchestrator, Any]:
    config = setup.config
    reservation = ports._begin_retry_request(
        config,
        config.max_attempts,
        allow_borrow=setup.flags.retry_bucket_cold_start_fix_enabled,
    )
    runtime = RequestRetryOrchestrator(
        setup.scope,
        config,
        reservation,
        RetryPolicy.from_settings(ResilienceFlags().current()),
        lambda: setup.route.host._client_gone(setup.route.handler.connection),
        tools_safe=setup.tools_safe,
        key_failover=lambda a, b, e: _key_failover(ports, setup.route, a, b, e),
        record_final_failure=record_final_failure,
    )
    return runtime, reservation


def run_request(
    route: Any,
    routes: Sequence[RouteSpec],
    *,
    ports: Any,
    order: Any = None,
    policy: Any = None,
) -> None:
    flags, config = RequestRetryFlags.read(), _config()
    route = ports._pin_effort(route)
    scope, safe = _request_scope(route, flags, ports)
    setup = _RetrySetup(route, scope, flags, config, safe)
    by_backend = {spec.backend: spec for spec in routes}
    order = tuple(order or by_backend)
    route_count = len(order)

    def record_final(backend: str, error: BaseException) -> None:
        spec = by_backend.get(backend)
        if spec is not None:
            _record_final_failure(route, spec, error, ports, route_count)

    runtime, reservation = _build_runtime(setup, ports, record_final)
    token = _CURRENT.set(scope)
    route.handler._request_retry_scope = scope
    try:
        body = ports.prepare_post_body(route)
        runtime.run(
            order,
            lambda b: _execute(route, by_backend[b], body, runtime, policy, ports, route_count),
        )
    except (RouteRefusal, PreSendTransientError, AdapterPreSendError) as error:
        # После keepalive-флаша заголовки нельзя заменить.
        if scope.headers_committed:
            _emit_committed_stream_error(route, error)
        else:
            emit_route_failure(route, error, [], [], None)
    finally:
        route.handler._request_retry_scope = None
        _CURRENT.reset(token)
        finalize_routes_exit(route, reservation)
        ports.flush_terminal(route)
