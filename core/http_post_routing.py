# pyright: reportImportCycles=false, reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
"""Разрешение модели и ограничений POST без исполнения транспорта."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, cast

from core import zero_canon_routing as _zcr
from core.fallback_admission import evaluate_route_budget_and_modality as evaluate_route_budget_and_modality
from core.http_post_access import _auth_allowed as _auth_allowed, _internal_allowed as _internal_allowed, _notes_allow as _notes_allow, _penalty_allowed as _penalty_allowed, _provider_allowed as _provider_allowed, _request_allowed as _request_allowed, has_valid_internal_service_key as has_valid_internal_service_key
from core.http_post_context import PostRequestContext
from core.http_post_ingress import clean_transport_request
from core.muse_usage_failover import check_muse_usage_gate as check_muse_usage_gate
from core.native_effort import native_effort as native_effort
from core.passthrough_autonomy import PassthroughOptions, prepare_passthrough_request, resolve_target_model
from core.provider_route_scope import backend_matches_provider as backend_matches_provider
from core.quarantine_v2_format import allow_probe_for_request as allow_probe_for_request, retry_after_header_seconds as retry_after_header_seconds
from core.request_id import current_request_id as current_request_id
from core.sizing_snapshot import resolve_attempt_sizing
from core.turn_dispatch import active_attempt_route_key, active_attempt_sizing
from core.sq_interactive_policy import try_allow_interactive
from core.sq_route_gate import selected_pair_allowed, sq_disabled_quota_allowed
from core.zero_canon_http import ZERO_CANON_HEADER_VALUE, ZeroCanonHttpError, filter_zero_canon_providers, parse_review_profile_headers


@dataclass(slots=True)
class PostRoute:
    """Данные одного разрешения; host остаётся живым портом фасада."""

    ingress: PostRequestContext
    request: dict[str, Any]
    model_id: str
    raw_model: object
    model_len: int
    model: dict[str, Any] = field(default_factory=dict)
    alias: Any = None
    alias_effort: str | None = None
    sizing_decision: Any = None

    @property
    def host(self) -> Any:
        return self.ingress.host

    @property
    def handler(self) -> Any:
        return self.ingress.handler

    def reject(self, status: int, kind: str, message: str) -> bool:
        self.handler._reject(status, kind, message, self.model_id, self.model_len)
        return False


@dataclass(frozen=True, slots=True)
class PreparedPostBody:
    """Общая чистая основа попыток, без route defaults и управляющего seed."""

    raw: bytes
    request: Mapping[str, Any]


def prepare_post_body(route: PostRoute) -> PreparedPostBody:
    """Очищает тело один раз, до наложения параметров любой попытки."""
    raw = route.ingress.raw
    if route.request != route.ingress.request:
        raw = route.host.json.dumps(route.request, ensure_ascii=False).encode("utf-8")
    raw, clean = clean_transport_request(raw, route.request, route.host._strip_passthrough_env)
    return PreparedPostBody(raw, MappingProxyType(dict(clean)))


def _resolve_route_sizing(backend_id: str, canonical_id: str) -> Any:
    """Переиспользует закреплённый sizing той же пары (backend, canonical_id), иначе разрешает один раз."""
    pinned = active_attempt_sizing.get()
    if pinned is not None and active_attempt_route_key.get() == (backend_id, canonical_id):
        return pinned
    return resolve_attempt_sizing(backend_id, canonical_id)


def _effective_route_model(selected_model: Mapping[str, Any], backend_id: str) -> Mapping[str, Any]:
    """Сохраняет top-level output_budget_injection, если маршрут не переопределяет его строгим bool."""
    routing = selected_model.get("routing")
    routes = routing.get("routes") if isinstance(routing, Mapping) else None
    if isinstance(routes, list):
        for item in routes:
            if isinstance(item, Mapping) and str(item.get("backend") or "").strip().lower() == backend_id.strip().lower():
                if type(val := item.get("output_budget_injection")) is bool:
                    return {**selected_model, "output_budget_injection": val}
                break
    return selected_model


def prepare_route_request(request: dict[str, Any], selected_model: dict[str, Any], canonical_id: str, alias_effort: str | None = None, effort_on: bool = True, *, sizing_decision: Any = None) -> dict[str, Any]:
    """Накладывает выбранный маршрут на чистый исходный запрос (клиент сильнее defaults)."""
    params = selected_model.get("params")
    prepared: dict[str, Any] = {**(cast(dict[str, Any], params) if isinstance(params, dict) else {}), **request}
    _ = prepared.pop("transport_seed", None)
    prepared["model"] = resolve_target_model(selected_model, canonical_id)
    backend_id = str(selected_model.get("backend") or "")
    sizing = sizing_decision if sizing_decision is not None else _resolve_route_sizing(backend_id, canonical_id)
    effective_model = _effective_route_model(selected_model, backend_id)
    prepared, error_code, error_message = evaluate_route_budget_and_modality(
        prepared, effective_model, model_id=canonical_id, enforce_image_support=False,
        enforce_headroom=False, sizing_decision=sizing,
    )
    if error_code is not None:
        raise ValueError(f"{error_code}: {error_message or error_code}")
    options = PassthroughOptions(alias_effort=alias_effort if request.get("reasoning_effort") is None else None, effort_on=effort_on)
    prepared, _ = prepare_passthrough_request(prepared, selected_model, canonical_id, options)
    return prepared


def _identify(context: PostRequestContext) -> PostRoute | None:
    raw_model = context.request.get("model")
    if not raw_model or not isinstance(raw_model, str):
        context.handler._reject(400, "invalid_model", "model must be a non-empty string", "unknown", 0)
        return None
    return PostRoute(context, dict(context.request), raw_model.strip(), raw_model, len(raw_model))


def _resolve_alias(route: PostRoute, models: Mapping[str, Any]) -> None:
    host = route.host
    if route.model_id in models or host.flag_enabled("DISABLE_MODEL_ALIASES"):
        return
    resolved = host._resolve_model_alias(route.model_id, models)
    if resolved:
        route.alias = resolved
        route.model_id = resolved[0]
        route.alias_effort = resolved[1] if len(resolved) > 1 else None


def _lookup_backend(backends: Any, name: str | None) -> Any:
    return getattr(backends, "get", lambda _n: None)(name) if isinstance(name, str) and backends is not None else None


def _backend_configs(host: Any) -> Mapping[str, Mapping[str, Any]]:
    return _zcr.backend_configs(host)


def _apply_filtered_routes(route: PostRoute, routing: dict[str, Any], kept: list[Any]) -> str | None:
    host = getattr(route, "host", None)
    routing_enabled = bool(host.flag_enabled("BRIDGE_TRANSPORT_ROUTING_ENABLED")) if host is not None else True
    return _zcr.apply_filtered_routes(route, routing, kept, routing_enabled=routing_enabled)


def _selected_backend_in_provider_scope(route: PostRoute, kept: list[Any] | None = None) -> bool:
    if (pid := route.ingress.provider_id) is None:
        return True
    scopes = getattr(route.host, "PROVIDER_SCOPES", None)
    allowed = cast(Mapping[str, Any], scopes).get(pid) if isinstance(scopes, Mapping) else None
    if allowed is not None:
        allowed_owners = (allowed,) if isinstance(allowed, str) else tuple(cast(Iterable[str], allowed))
        backends = getattr(route.host, "BACKENDS", None)
        for item in kept or (route.model,):
            adapter = _lookup_backend(backends, cast(dict[str, Any], item).get("backend") if isinstance(item, dict) else None)
            if not (owner := getattr(adapter, "owned_by", "")) or owner not in allowed_owners:
                break
        else:
            return True
    route.handler._reply_error(400, f"Model '{route.raw_model}' is not available for provider '{pid}'", code="model_not_in_provider_scope")
    return False


def _zero_canon_route_allowed(route: PostRoute) -> bool:
    cached = getattr(route.handler, "_review_profile", None)
    try:
        profile = cached if cached is not None else parse_review_profile_headers(getattr(route.handler, "headers", None))
        if profile != ZERO_CANON_HEADER_VALUE:
            return True
        routing = route.model.get("routing")
        routes = cast(dict[str, Any], routing).get("routes") if isinstance(routing, dict) else None
        kept = filter_zero_canon_providers(cast(list[Any], routes) if isinstance(routes, list) else [route.model], profile, provider_configs=_backend_configs(route.host), model_id=route.model_id)
    except ZeroCanonHttpError as exc:
        return route.reject(exc.status_code, exc.code, str(exc))
    if not kept:
        return route.reject(503, "route_unavailable", "no Zero-Canon eligible provider is available")
    if isinstance(routing, dict) and isinstance(routes, list):
        if _apply_filtered_routes(route, cast(dict[str, Any], routing), kept) is None:
            return route.reject(503, "route_unavailable", "no active Zero-Canon route with positive weight")
    return _selected_backend_in_provider_scope(route, kept)


def _finalize_route_model(route: PostRoute) -> bool:
    routing = cast(dict[str, Any], raw) if isinstance(raw := route.model.get("routing"), dict) else None
    if routing is not None:
        backend, legacy, disabled = route.model.get("backend"), routing.get("legacy_backend"), routing.get("disabled_backend")
        if legacy not in (None, backend) and (disabled is None or backend != disabled):
            _ = route.model.pop("routing", None)
            routing = None
    if routing is not None and not route.host.flag_enabled("BRIDGE_TRANSPORT_ROUTING_ENABLED") and routing.get("disabled_backend"):
        route.model["backend"] = routing["disabled_backend"]
    return _zero_canon_route_allowed(route)


def resolve_post_route(context: PostRequestContext) -> PostRoute | None:
    """Разрешает alias и каталог, не создавая попытку и не вызывая RNG."""
    route = _identify(context)
    if route is None or not _notes_allow(route, route.model_id):
        return None
    requested_id, host = route.model_id, route.host
    fleet = cast(dict[str, Any], host.FLEET) if isinstance(host.FLEET, dict) else {}
    models: Mapping[str, Any] = cast(Mapping[str, Any], fleet.get("models", {})) if isinstance(fleet.get("models"), Mapping) else {}
    _resolve_alias(route, models)
    if route.model_id in models:
        route.model = dict(cast(Mapping[str, Any], models[route.model_id]))
    if not _request_allowed(route, requested_id):
        return None
    route.handler._telemetry_meta(model=route.model_id)
    if route.model_id not in models:
        route.handler._reject(404, "model_not_found", "model is not in the catalogue", "unknown", route.model_len)
        return None
    return route if check_muse_usage_gate(route) and _finalize_route_model(route) else None


def log_route(route: PostRoute, mode: str) -> None:
    """Сохраняет прежнюю запись выбранного пути в существующем host logger."""
    alias = route.model_id + "-" + route.alias[1] if route.alias else "-"
    route.host._log(f"chat route={mode} model={route.model_id} alias={alias} {route.handler._trace_log_fields()}")


def native_autonomy(route: PostRoute) -> tuple[Any, str] | None:
    """Применяет существующую политику autonomy выбранного CLI."""
    host = route.host
    try:
        if str(route.model.get("backend") or "").strip().lower() == "droid":
            sub = str(route.handler.headers.get("X-Subagent-Id") or "") or None
            decision = host.resolve_autonomy_decision(route.request.get("autonomy"), "DROID", subagent_id=sub, require_subagent=True)
            return decision.value, decision.source
        host.validate_autonomy_request(route.request.get("autonomy"))
    except host.AutonomyViolation as error:
        _ = route.reject(400, error.reason, str(error))
        return None
    return route.request.get("autonomy"), "request"

def _route_admission_allowed(route: PostRoute) -> bool:
    req, model = getattr(route, "request", None), getattr(route, "model", None)
    if not isinstance(req, Mapping) or not isinstance(model, Mapping):
        return True
    selected_model = cast(Mapping[str, Any], model)
    canonical_id = str(getattr(route, "model_id", "") or "")
    backend_id = str(selected_model.get("backend") or "")
    sizing = getattr(route, "sizing_decision", None)
    if sizing is None:
        sizing = _resolve_route_sizing(backend_id, canonical_id)
        if hasattr(route, "sizing_decision"):
            route.sizing_decision = sizing
    effective_model = _effective_route_model(selected_model, backend_id)
    _, error_code, error_message = evaluate_route_budget_and_modality(
        cast(Mapping[str, Any], req), effective_model, model_id=canonical_id, enforce_image_support=False,
        enforce_headroom=False, sizing_decision=sizing,
    )
    return route.reject(400, error_code, error_message or error_code) if error_code is not None else True

def _quarantine_route_allowed(route: PostRoute) -> bool:
    transport = str(route.model.get("backend") or "").strip().lower() or None
    if try_allow_interactive(route, "selected", transport_id=transport):
        return True
    if not selected_pair_allowed(route) or not sq_disabled_quota_allowed(route, transport):
        return False
    if (denial := route.host._quarantine_denial(route.model_id, route.handler.headers.get("X-Subagent-Id"))) is None:
        return True
    route.handler._log_reject(denial.reason, route.model_id, route.model_len)
    route.handler.close_connection = True
    route.handler._send(denial.http, denial.body())
    return False

def selected_route_allowed(route: PostRoute) -> bool:
    """Сохраняет post-selection deny и проверку отложенной авторизации."""
    handler, host = route.handler, route.host
    if str(route.model.get("backend") or "").strip().lower() == "droid":
        trace = getattr(handler, "_trace", None) or host._resolve_trace(dict(handler.headers.items()), route.request)
        if host.denied_subagent("DROID", str(handler.headers.get("X-Subagent-Id") or ""), trace.subagent_id):
            return route.reject(403, "droid_forbidden_for_role", "droid route is forbidden for this subagent role")
    if not _quarantine_route_allowed(route):
        return False
    if route.ingress.deferred_passthrough_auth:
        selected = host.BACKENDS.get(route.model["backend"])
        if not isinstance(selected, host.PassthroughAdapter) or not selected.validate_client_token(host._extract_auth_token(handler)):
            route.ingress.send_error(401, "auth_error", "unauthorized")
            return False
    return _route_admission_allowed(route)


__all__ = ("PostRoute", "PreparedPostBody", "evaluate_route_budget_and_modality", "prepare_post_body", "prepare_route_request", "_notes_allow", "_internal_allowed", "_penalty_allowed", "_provider_allowed", "selected_route_allowed")
