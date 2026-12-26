"""Композиция HTTP и passthrough через живые порты server, без обратного импорта."""
from __future__ import annotations
import os
import sys
import re
import threading
import time
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass, field, fields, replace
from typing import Any
from core.backend_adapter import PreSendTransientError as AdapterPreSendError
from core.model_modalities import supports_images
from core.operation_ledger import durable_retry_ledger_enabled
from core.request_retry_budget import begin_ledger_request, ledger_attempt_scope, ledger_bound_route
from core.effort_policy import pin_wire_effort
from core.exec_loop_facade import dispatch_passthrough_attempt, exec_effect_blocks_failover
from core.http_post_dispatch import _cleanup_post, _passthrough, dispatch_route
from core.http_post_ingress import begin_post, read_post_request
from core.http_post_routing import prepare_post_body, resolve_post_route, selected_route_allowed
import core.passthrough_effort_map as _pem
from core.passthrough_exchange import _validate_endpoint, internal_trace_scope
from core.passthrough_turn_store import _RecordingSink, begin_attempt, flush_terminal, note_attempt_error, passthrough_headers, record_outcome, register_turn, turn_lifecycle
from core.provider_route_scope import dispatch_scoped_single, filter_dispatch_routes, has_scoped_routes
from core.quota_classifier import QuotaRules
from core.retry_control import MAX_TOTAL_ATTEMPTS_LIMIT, CircuitPolicy, RetryReservation, RetrySizing, RetryTokenBucket, RouteCandidate
from core.route_cb import RouteCB, RouteCBConfig, RouteCircuitBreaker, resolve_provider
from core.route_cb_guard import acquire_cb_guard, get_route_cb
from core.route_attempts import AttemptPhase, AttemptState, RouteAttempt, RouteFailover, RouteRefusal, failover_from_mapping
from core.route_failure_telemetry import finalize_passthrough_serve, finalize_routes_exit
from core.refusal_policy import SQGateRefusal
from core.http_error_boundary import handle_post_exception
from core.sq_http_boundary import SQ_STORAGE_UNAVAILABLE, SQRequestBoundaryState, is_sq_boundary_error, should_skip_route_cb, sq_request_boundary
from core.sq_route_gate import emit_gated_route_failure as emit_route_failure
from core.route_eligibility import EligibilityFacts, request_snapshot, route_eligible
from core.route_health_policy import RetryBudgetConfig, compute_attempt_decision
from core.routing_contract import ROUTING_ALGORITHM, PreSendTransientError, parse_routes
from core.routing_weights_runtime import base_model_routing as _model_routing, effective_model_routing  # noqa: F401
from core.transport_credentials import credential_ready
from core.transport_routing import route_order
from core.transport_settings import ROUTING_FLAG, resolve_transport_seed
from core.wave1_contract_hook import observe_post_contract

_SAFE_EFFORT_HEADER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

def _sanitize_effort_header_token(value: object) -> str:
    """Строгий ASCII-токен для HTTP-заголовков X-Effort-* (без CR/LF и не-ASCII)."""
    norm = value.strip().lower() if isinstance(value, str) else ""
    return norm if _SAFE_EFFORT_HEADER_RE.fullmatch(norm) else ""

@dataclass(frozen=True)
class PassthroughCall:
    """Прежние аргументы HTTP-шва без изменения публичного метода handler."""
    adapter: Any
    raw: bytes
    request: dict[str, Any]
    model_id: str
    hub_auth_ok: bool = False
    effort_clamp: tuple[str, str] | None = None

def serve_passthrough(handler: Any, host: Any, call: PassthroughCall) -> None:
    """Сохраняет headers, liveness, telemetry и единственную фиксацию исхода."""
    adapter, started = call.adapter, time.monotonic()
    handler._telemetry_meta(route_mode="passthrough", backend_id=adapter.id, model=call.model_id)
    host._log(f"passthrough route model={call.model_id} backend={adapter.id} {handler._trace_log_fields()}")
    raw, request = host._strip_passthrough_env(call.raw, call.request)
    live_id = host.new_passthrough_turn_id() if host.flag_enabled(host.FLAG_TELEMETRY) else ""
    window = host.passthrough_window(adapter.limits, handler.path, request) if live_id else None
    client_id = handler.headers.get("X-Turn-Id") or ""
    turn = register_turn(handler, host, client_id, live_id, call.model_id) if client_id else None
    if client_id and turn is None:
        return
    extra_headers = host._trace_headers(handler._trace)
    headers = [*extra_headers, ("X-Turn-Id", client_id or live_id)] if client_id or live_id else list(extra_headers)
    if call.effort_clamp is not None and len(call.effort_clamp) == 2:
        req_e = _sanitize_effort_header_token(call.effort_clamp[0])
        eff_e = _sanitize_effort_header_token(call.effort_clamp[1])
        if req_e and eff_e and req_e != eff_e:
            headers.extend((("X-Effort-Requested", req_e), ("X-Effort-Effective", eff_e), ("X-Effort-Degraded", "true")))
    sink = host._HandlerSink(handler, extra_headers=headers)
    from core.passthrough_turn_store import ledger_publication_sink
    sink = ledger_publication_sink(sink)
    sink = sink if turn is None else _RecordingSink(sink)
    attempt = getattr(handler, "_transport_attempt", None)
    sink.accepts_presend_errors, sink.presend_deadline = attempt is not None and not getattr(handler, "_headers_already_sent", False), attempt.deadline_s if attempt is not None else None
    from core.request_retry_scope import current_scope
    from core.request_retry_sink import RequestAttemptSink
    retry_scope = current_scope()
    if retry_scope is not None:
        sink = RequestAttemptSink(sink, retry_scope)
        sink.accepts_presend_errors = not retry_scope.content_committed
    try:
        with turn_lifecycle(host.TURN_MANAGER, turn, sink), internal_trace_scope(extra_headers):
            if live_id:
                host.get_registry().register(live_id, host._owner_token_hash(handler), window)
            adapter.handle(path=handler.path, raw_body=raw, request=request, headers=passthrough_headers(handler, host, call), sink=sink, **({"window": window} if live_id else {}))
            if isinstance(sink, RequestAttemptSink):
                sink.finish()
        record_outcome(handler, host, sink, call.model_id, (adapter.id, None))
    except RouteRefusal as error:
        attempt.advance_to(AttemptPhase.RESPONSE_HEADERS, error.status_code)
        record_outcome(handler, host, sink, call.model_id, (adapter.id, error))
        raise
    finally:
        host.get_registry().finish(live_id)
        finalize_passthrough_serve(handler, host, sink, started)

def _plain_params(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain_params(item) for key, item in value.items()}
    return [_plain_params(item) for item in value] if isinstance(value, tuple) else value

def _selected(route: Any, spec: Any) -> tuple[Any, Any]:
    model = {**route.model, "backend": spec.backend, "params": _plain_params(spec.params)}
    model.update({name: value for name in ("upstream_model", "default_effort", "context_window", "max_tokens") if (value := getattr(spec, name)) is not None})
    model.update({name: list(value) for name in ("efforts", "input") if (value := getattr(spec, name))})
    adapter = route.host.BACKENDS.get(spec.backend)
    if adapter is not None and spec.credential_ref is not None:
        adapter = copy(adapter)
        adapter.config = {**adapter.config, "api_key_ref": spec.credential_ref}
    return replace(route, model=model), adapter

def _eligible(route: Any, spec: Any, policy: Any) -> bool:
    selected, adapter = _selected(route, spec)
    if adapter is None:
        return False
    passthrough = isinstance(adapter, route.host.PassthroughAdapter)
    try:
        if passthrough:
            _validate_endpoint(adapter)
        preflight, healthy = adapter.preflight()[0], adapter.is_healthy()
        member = any(model.id == route.model_id for model in adapter.get_models())
        circuit = route.host.RESILIENCE.snapshot((spec.backend,))["backends"][spec.backend]
        ready = all((adapter.config.get("enabled", True), preflight, healthy, member, not passthrough or credential_ready(adapter.config)))
        # preflight/is_healthy выше — свежие локальные проверки, не кэш probe.
        facts = EligibilityFacts(ready=ready, circuit_open=circuit["state"] == "OPEN", blocked_models=(), probe_age_s=0.0, max_stale_age_s=0.0, env_drift_keys=(), supports_images=supports_images(selected.model, getattr(route, "model_id", "")), backend_kind=adapter.kind)
        return route_eligible(spec, facts, policy)
    except (ValueError, OSError) as exc:
        if is_sq_boundary_error(exc):
            raise
        return False

@dataclass
class _RuntimeState:
    """Process-wide retry bucket и circuit breaker: состояние переживает запросы."""
    lock: Any = field(default_factory=threading.Lock)
    bucket: RetryTokenBucket | None = None
    sizing: RetrySizing | None = None
    breaker: RouteCircuitBreaker | None = None
    route_cb: RouteCB | None = None
    route_cb_config: RouteCBConfig | None = None

_RUNTIME = _RuntimeState()

def _begin_retry_request(config: RetryBudgetConfig, eligible_routes: int, *, allow_borrow: bool | None = None) -> RetryReservation:
    from core.request_retry_budget import begin_retry_request
    from core.runtime_env import flag_enabled
    if durable_retry_ledger_enabled():
        return begin_ledger_request()
    if allow_borrow is None:
        allow_borrow = flag_enabled("retry_bucket_cold_start_fix_enabled")
    return begin_retry_request(_RUNTIME, config, eligible_routes, allow_borrow=allow_borrow)

def _retry_token(reservation: RetryReservation | None) -> bool:
    """Только расход собственной резервации запроса; без неё — отказ."""
    return reservation.consume() if reservation is not None else False

def _breaker() -> RouteCircuitBreaker:
    """Legacy singleton сохраняет здоровье доменов при BRIDGE_ROUTE_CB_ENABLED=0."""
    return get_route_cb(_RUNTIME)[1] or RouteCircuitBreaker(CircuitPolicy())

def _effort(route: Any) -> str:
    return _pem.logical_effort(getattr(route, "request", None), getattr(route, "alias_effort", None), getattr(route, "model", None))

def _pin_effort(route: Any) -> Any:
    """Закрепляет replay-effort в payload до наложения параметров маршрута."""
    request = getattr(route, "request", None)
    if not isinstance(request, Mapping):
        return route
    if not (effort := _effort(route)) or request.get("reasoning_effort") == effort or (effort == "off" and _pem.is_thinking_disabled(request)):
        return route
    route.request = pin_wire_effort(dict(request), effort)
    return route

def _attempt(route: Any, spec: Any, body: Any, attempt: RouteAttempt) -> None:
    selected, adapter = _selected(route, spec)
    selected, body = _pem.apply_attempt_effort_map(selected, adapter, body)
    begin_attempt(route.handler, attempt)
    try:
        if not selected_route_allowed(selected):
            return
        with ledger_attempt_scope():
            _dispatch_attempt(selected, adapter, body, spec)
    finally:
        route.handler._transport_attempt = None

def _dispatch_attempt(selected: Any, adapter: Any, body: Any, spec: Any) -> None:
    dispatch_passthrough_attempt(selected, adapter, body, spec, _passthrough, dispatch_route)

def _replay_gate(route: Any, state: AttemptState | None, config: RetryBudgetConfig, declared: RouteFailover | None = None) -> bool:
    if exec_effect_blocks_failover(route.handler):
        return False
    from core.request_retry_replay import replay_gate
    return replay_gate(route, state, config, declared, _effort(route))

def _backend_config(route: Any, backend: str) -> Any:
    registries = getattr(route.host, "BACKENDS", None)
    adapter = registries.get(backend) if callable(getattr(registries, "get", None)) else None
    return getattr(adapter, "config", None)

def _route_failover(route: Any, backend: str) -> RouteFailover:
    return failover_from_mapping(_backend_config(route, backend))

def _credential_scope(route: Any, spec: Any) -> str:
    """Уникальный scope учётных данных слота (чтобы 429 одного слота не блокировал соседний)."""
    ref = getattr(spec, "credential_ref", None)
    if isinstance(ref, str) and ref:
        return ref
    cfg = _backend_config(route, spec.backend)
    if isinstance(cfg, Mapping):
        for key in ("api_key_ref", "quota_group", "api_key_env"):
            val = cfg.get(key)
            if isinstance(val, str) and val:
                return val
    return f"backend:{spec.backend}"

_emit_route_failure = emit_route_failure

@ledger_bound_route
def _run_routes(route: Any, routes: Any, seed: str, policy: Any) -> None:
    from core.request_retry_dispatch import run_routes_if_enabled
    if run_routes_if_enabled(route, routes, seed, policy, sys.modules[__name__]):
        return
    from core.passthrough_key_failover import build_failover_walk, record_route_failure
    defaults = RetryBudgetConfig()
    config = RetryBudgetConfig(**{field.name: type(getattr(defaults, field.name))(os.environ.get("BRIDGE_TRANSPORT_" + field.name.upper(), getattr(defaults, field.name))) for field in fields(defaults)})
    config, started, last_error, state = replace(config, max_attempts=min(config.max_attempts, MAX_TOTAL_ATTEMPTS_LIMIT)), time.monotonic(), None, None
    by_backend, model = {spec.backend: spec for spec in routes}, {**route.model, "routing": {"enabled": True, "algorithm": ROUTING_ALGORITHM, **route.model["routing"]}}
    order = tuple(route_order(route.model_id, model, seed, getattr(route.handler._trace, "subagent_id", None), routes))
    route = _pin_effort(route)
    body, needs_token, breakers, reservation = prepare_post_body(route), False, get_route_cb(_RUNTIME), _begin_retry_request(config, len(order))
    if durable_retry_ledger_enabled():
        config = replace(config, max_attempts=reservation.max_total_attempts)
    refusals, quota_skipped, cb_blocked, declared, quota_rules, walk = [], [], [], None, QuotaRules.from_config(), build_failover_walk(order, config)
    try:
        while (backend := walk.next_slot()) is not None:
            if route.host._client_gone(route.handler.connection):
                return
            spec, now = by_backend[backend], time.monotonic()
            decision = compute_attempt_decision(config, walk.transient_failures, now - started)
            if not decision.allow_retry or not _replay_gate(route, state, config, declared):
                break
            if not _eligible(route, spec, policy):
                continue
            candidate = RouteCandidate(route_id=spec.backend, origin=route.model_id, node=spec.backend, credential_scope=_credential_scope(route, spec), identity=f"{route.model_id}:{_effort(route)}")
            failover = _route_failover(route, backend)
            guard = acquire_cb_guard(breakers, candidate, (resolve_provider(route, spec), route.model_id, spec.backend), now, len(parse_routes(route.model) if "routes" in (route.model.get("routing") or {}) else ()))
            if guard.blocked:
                if guard.quota_refusal is not None:
                    quota_skipped.append((backend, guard.quota_refusal, failover))
                if guard.blocked_key is not None:
                    cb_blocked.append(guard.blocked_key)
                continue
            attempt = RouteAttempt(decision.attempt_budget_s, now + decision.attempt_budget_s, time.monotonic)
            try:
                if needs_token and not _retry_token(reservation):
                    break
                attempt.advance(AttemptPhase.CONNECTING)
                _attempt(route, spec, body, attempt)
                attempt.advance_to(AttemptPhase.COMMITTED)
                guard.succeed(time.monotonic())
                return
            except SQGateRefusal as error:
                last_error = error
            except (RouteRefusal, PreSendTransientError, AdapterPreSendError) as error:
                recorded_refusal = guard.record_error(error, route.host, failover, quota_rules)
                needs_token = record_route_failure(walk, backend, error)
                if isinstance(error, RouteRefusal) and recorded_refusal is not None:
                    attempt.advance_to(AttemptPhase.RESPONSE_HEADERS, error.status_code)
                    if failover.opt_in or error.status_code == 429:
                        refusals.append((backend, recorded_refusal, failover))
                        declared = failover if failover.opt_in else declared
                # Обход пула — core.key_failover_policy (через passthrough_key_failover); timed_out — наблюдённый факт дедлайна попытки.
                state = replace(attempt.state, timed_out=not isinstance(error, RouteRefusal) and attempt.remaining_s() <= 0)
                last_error = note_attempt_error(route, backend, recorded_refusal if recorded_refusal is not None else error)
            except BaseException as exc:
                if not should_skip_route_cb(exc):
                    guard.record_exception(exc)
                    raise
                if sq_request_boundary(route.handler).phase is not SQRequestBoundaryState.NOT_STARTED:
                    raise
                last_error = SQGateRefusal(error_code=SQ_STORAGE_UNAVAILABLE)
                last_error.__cause__ = exc
                break
            finally:
                guard.release()
        retry_after = breakers[0].retry_after_s(cb_blocked, time.monotonic()) if breakers[0] is not None and cb_blocked and walk.attempts == 0 else None
        emit_route_failure(route, last_error, refusals, quota_skipped, retry_after)
    finally:
        finalize_routes_exit(route, reservation)
        flush_terminal(route)

def _request_policy(route: Any) -> Any:
    """Объединяет все источники ролей: header не может скрыть роль в body."""
    request = {**route.request, "canonical_model_id": route.model_id}
    if request.get("reasoning_effort") is None and route.alias_effort is not None:
        request["reasoning_effort"] = route.alias_effort
    policy, trace_role = request_snapshot(request), getattr(getattr(route.handler, "_trace", None), "subagent_id", None)
    header_policy = request_snapshot({"model": route.model_id, "headers": dict(route.handler.headers.items()), "trace_subagent_id": trace_role if isinstance(trace_role, str) else None})
    return replace(policy, role_ids=policy.role_ids + header_policy.role_ids, excluded=policy.excluded | header_policy.excluded)
@ledger_bound_route
def _dispatch(route: Any) -> None:
    routing = effective_model_routing(route.model_id, route.model)
    if not (route.host.flag_enabled(ROUTING_FLAG) and routing and routing.get("enabled", True)):
        from core.request_retry_dispatch import run_single_if_enabled
        if run_single_if_enabled(route, routing, sys.modules[__name__]):
            return
        with ledger_attempt_scope():
            scoped_dispatch: Any = dispatch_scoped_single
            scoped_dispatch(route, routing, _pem.apply_attempt_effort_map, prepare_post_body, dispatch_route)
        return
    route = replace(route, model={**route.model, "routing": routing})
    if route.model_id.endswith("-" + route.model["backend"]) and not selected_route_allowed(route):
        return
    policy = _request_policy(route)
    all_specs = tuple(parse_routes(route.model))
    routes = tuple(spec for spec in all_specs if _eligible(route, spec, policy))
    if not routes and policy.requires_images and all_specs:
        text_policy = replace(policy, requires_images=False)
        text_routes = tuple(spec for spec in all_specs if _eligible(route, spec, text_policy))
        if has_scoped_routes(route, text_routes):
            _ = route.reject(
                400,
                "image_input_not_supported",
                f"model '{route.model_id}' does not support image input "
                "on any eligible transport",
            )
            return
    if (routes := filter_dispatch_routes(route, routes)) is None:
        return
    seed = resolve_transport_seed(dict(route.handler.headers.items()), {**route.request, **route.ingress.transport_controls})
    _run_routes(route, routes, seed, policy)

# Граница фасада handle_post: обработка исключений вынесена в
# core/http_error_boundary.py (handle_post_exception), чтобы фасад оставался
# тонким делегатом и не смешивал маршрутизацию с политикой ошибок
# (SQ -> 503, TransportControlError -> 400, прочие ValueError -> 500 и лог).
def handle_post(handler: Any, host: Any) -> None:
    """Общие auth/admission/alias и routing для всех API/CLI-входов."""
    context = None
    try:
        if (context := begin_post(handler, host)) is None:
            return
        if read_post_request(context) and observe_post_contract(context) and (route := resolve_post_route(context)) is not None:
            _dispatch(route)
    except Exception as exc:
        handle_post_exception(handler, host, exc)
    finally:
        if context is not None:
            _cleanup_post(context)
