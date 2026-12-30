'''Композиция включённого владельца повторов запроса; устаревший путь остаётся отдельным.'''
from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from typing import Any

from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.log_redaction import redact_log_text
from core.passthrough_client_gone import clear_handler_client_gone_latched, client_gone_terminal_enabled, is_handler_client_gone_latched
from core.refusal_dispatch_policy import AttemptErrorAction, classify_attempt_error, effective_recorded_refusal
from core.refusal_error_view import MAX_REFUSAL_ERROR_WIRE_BYTES, extract_refusal_error_view
from core.request_retry_orchestrator import RequestRetryOrchestrator
from core.request_retry_scope import RequestRetryFlags, RequestRetryScope, _CURRENT
from core.resilience import ResilienceFlags, RetryPolicy
from core.quota_classifier import QuotaRules
from core.retry_control import MAX_TOTAL_ATTEMPTS_LIMIT, RouteCandidate
from core.route_attempts import STATELESS_REPLAY_ENDPOINTS, AttemptPhase, RouteAttempt, RouteRefusal
from core.route_cb import resolve_provider
from core.route_cb_guard import CBAttemptGuard, acquire_cb_guard, get_route_cb
from core.route_failure_telemetry import finalize_routes_exit
from core.request_retry_budget import ledger_failover_check
from core.request_retry_refusal import _blocked_refusal
from core.retry_policy_engine import make_record_final_failure
from core.route_health_policy import RetryBudgetConfig
from core.routing_contract import PreSendTransientError, RouteSpec
from core.sq_route_gate import emit_gated_route_failure as emit_route_failure
from core.stream_framing import format_stream_error_sse


def run_routes_if_enabled(route: Any, routes: Sequence[RouteSpec], seed: str, policy: Any, ports: Any) -> bool:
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


_FAILOVER_STATUS_CODES = frozenset((401, 402, 403, 429))
_QUOTA_STATUS_CODES = frozenset((429,))
_PAYMENT_REQUIRED = 402


def _is_quota_failover(error_status: int, category: str, *, opt_in: bool) -> bool:
    """Квотный ли это failover: `429`, категория `QUOTA` или `402` только при явном `quota_failover_opt_in`."""
    return error_status in _QUOTA_STATUS_CODES or category == 'QUOTA' or (error_status == _PAYMENT_REQUIRED and opt_in)


def _key_failover(ports: Any, route: Any, source: str, target: str, error: BaseException) -> bool:
    from core.error_taxonomy import classify_upstream_error
    from core.replay_policy import quota_failover_eligibility
    from core.route_attempts import parse_upstream_error

    if not isinstance(error, RouteRefusal) or error.status_code not in _FAILOVER_STATUS_CODES:
        return False
    current, next_route = ports._route_failover(route, source), ports._route_failover(route, target)
    if not current.matches(error.status_code, error.response_body):
        return False
    if error.status_code == _PAYMENT_REQUIRED and not current.quota_failover_opt_in:
        return False  # явный gate до quota_failover_eligibility
    code, message = parse_upstream_error(error.response_body)
    category = classify_upstream_error(f'{code} {message}').category
    if _is_quota_failover(error.status_code, category, opt_in=current.quota_failover_opt_in):
        return quota_failover_eligibility(
            current.quota_group,
            (next_route.quota_group,),
            current.quota_failover_opt_in,
        ).eligible
    return source != target


@dataclass(frozen=True)
class _AttemptContext:
    route: Any
    spec: Any
    body: Any
    runtime: RequestRetryOrchestrator
    policy: Any
    ports: Any
    route_count: int
    key_failover_check: Any = None


def _acquire_attempt_guard(ctx: _AttemptContext) -> tuple[float, CBAttemptGuard]:
    now = time.monotonic()
    candidate = RouteCandidate(
        ctx.spec.backend,
        ctx.route.model_id,
        ctx.spec.backend,
        ctx.ports._credential_scope(ctx.route, ctx.spec),
        f'{ctx.route.model_id}:{ctx.ports._effort(ctx.route)}',
    )
    guard = acquire_cb_guard(
        get_route_cb(ctx.ports._RUNTIME),
        candidate,
        (resolve_provider(ctx.route, ctx.spec), ctx.route.model_id, ctx.spec.backend),
        now,
        ctx.route_count,
    )
    return now, guard


def _record_attempt_error(ctx: _AttemptContext, guard: CBAttemptGuard, error: BaseException) -> BaseException:
    if client_gone_terminal_enabled() and is_handler_client_gone_latched(ctx.route.handler):
        return error
    action = classify_attempt_error(error)
    if action is AttemptErrorAction.LOCAL_NEUTRAL:
        return error  # локальный отказ не трогает CB, SQ и deferred_error
    defer = ctx.runtime.should_defer_failure(error)
    ctx.runtime.deferred_error = error if defer else None
    recorded: RouteRefusal | None = None
    if not defer:
        if action is AttemptErrorAction.UPSTREAM_REFUSAL and isinstance(error, RouteRefusal):
            failover = ctx.ports._route_failover(ctx.route, ctx.spec.backend)
            recorded = guard.record_error(error, ctx.route.host, failover, QuotaRules.from_config())
        else:
            guard.record_exception(error)
    if recorded is not None:
        ctx.runtime.effective_error = recorded
        ctx.runtime._effective_error_source = error
    ctx.ports.note_attempt_error(ctx.route, ctx.spec.backend, effective_recorded_refusal(error, recorded))
    return effective_recorded_refusal(error, recorded)


def _finish_attempt(ctx: _AttemptContext, guard: CBAttemptGuard) -> None:
    plan = getattr(ctx.route.handler, '_exec_plan', None)
    lease = getattr(ctx.route.handler, '_exec_lease', None)
    ctx.runtime.scope.possible_effect_reached |= bool(getattr(lease, 'possible_effect_reached', False))
    if plan is not None:
        ctx.runtime.scope.execution_mode = str(plan.execution_mode)
        ctx.runtime.tools_safe &= plan.execution_mode != 'server'
    guard.release()


def _execute_attempt(ctx: _AttemptContext) -> None:
    if ctx.policy is not None and not ctx.ports._eligible(ctx.route, ctx.spec, ctx.policy):
        raise RouteRefusal(503)
    now, guard = _acquire_attempt_guard(ctx)
    if guard.blocked:
        raise _blocked_refusal(guard, now)
    budget = min(ctx.runtime.attempt_timeout_s, ctx.runtime.deadline - now)
    attempt = RouteAttempt(budget, now + budget, time.monotonic)
    attempt.advance(AttemptPhase.CONNECTING)
    try:
        clear_handler_client_gone_latched(ctx.route.handler)
        if getattr(ctx.route.handler, '_slot_ref', None) is not None:
            ctx.route.handler._slot_ref = 'none'
        check = ctx.key_failover_check
        with ledger_failover_check(
            (lambda err: bool(check(ctx.spec.backend, err))) if callable(check) else None
        ):
            ctx.ports._attempt(ctx.route, ctx.spec, ctx.body, attempt)
        if not (client_gone_terminal_enabled() and is_handler_client_gone_latched(ctx.route.handler)):
            guard.succeed(time.monotonic())
    except BaseException as error:
        _record_attempt_error(ctx, guard, error)
        raise  # наружу уходит исходный error: на его identity опирается планировщик
    finally:
        _finish_attempt(ctx, guard)
        ctx.runtime.note_telemetry(ctx.route)


def _execute(*args: Any) -> None:
    _execute_attempt(_AttemptContext(*args))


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
    event = format_stream_error_sse(msg, model=route.model_id, code=code, error_type=err_type)
    route.handler._emit(event)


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


def _build_runtime(setup: _RetrySetup, ports: Any) -> tuple[RequestRetryOrchestrator, Any]:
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
    )
    return runtime, reservation


def _make_key_failover_check(
    *, flags: Any, scope: Any, runtime: Any, route: Any, ports: Any, order: tuple[Any, ...]
) -> Any:
    def check(backend: Any, error: BaseException) -> bool:
        if not flags.request_retry_failover_enabled:
            return False
        if backend not in order:
            return False
        idx = order.index(backend)
        if idx >= len(order) - 1:
            return False
        next_backend = order[idx + 1]
        if scope.content_committed or scope.possible_effect_reached:
            return False
        if not runtime.tools_safe:
            return False
        if scope.endpoint not in STATELESS_REPLAY_ENDPOINTS:
            return False
        if scope.headers_committed and not flags.retry_after_keepalive_headers_enabled:
            return False
        if route.host._client_gone(route.handler.connection):
            return False
        return bool(_key_failover(ports, route, backend, next_backend, error))

    return check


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
    runtime, reservation = _build_runtime(setup, ports)
    runtime.record_final_failure = make_record_final_failure(route, by_backend, ports, route_count)
    token = _CURRENT.set(scope)
    route.handler._request_retry_scope = scope
    key_failover_check = _make_key_failover_check(
        flags=flags, scope=scope, runtime=runtime, route=route, ports=ports, order=order
    )
    try:
        body = ports.prepare_post_body(route)
        runtime.run(
            order,
            lambda b: _execute(
                route, by_backend[b], body, runtime, policy, ports, route_count, key_failover_check
            ),
        )
    except (RouteRefusal, PreSendTransientError, AdapterPreSendError) as error:
        wire_error = effective_recorded_refusal(error, runtime.effective_error_for(error))
        # После keepalive-флаша заголовки нельзя заменить.
        if scope.headers_committed:
            _emit_committed_stream_error(route, wire_error)
        else:
            emit_route_failure(route, wire_error, [], [], None)
    finally:
        route.handler._request_retry_scope = None
        _CURRENT.reset(token)
        finalize_routes_exit(route, reservation)
        ports.flush_terminal(route)
