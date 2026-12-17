# pyright: reportImportCycles=false
"""Access gates for POST requests, independent of transport execution."""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from core.native_effort import native_effort
from core.provider_route_scope import backend_matches_provider
from core.quarantine_v2_format import (
    allow_probe_for_request,
    retry_after_header_seconds,
)
from core.request_id import current_request_id
from core.sq_interactive_policy import try_allow_interactive
from core.sq_route_gate import aggregate_route_allowed

if TYPE_CHECKING:
    from core.http_post_routing import PostRoute


def _notes_allow(route: PostRoute, model_id: str) -> bool:
    if route.handler.headers.get(
        "X-Bypass-Model-Filter"
    ) == "1" or not route.host._MODEL_NOTES_FILTER.is_blocked(model_id):
        return True
    route.handler._send(
        503,
        {
            "error": {
                "message": "Model temporarily blocked by operational limits",
                "type": "model_limit_blocked",
                "code": 503,
            }
        },
    )
    return False


def has_valid_internal_service_key(host: Any, headers: Mapping[str, str] | Any) -> bool:
    """Проверяет X-Internal-Service-Key constant-time сравнением с ключом хоста/env."""
    key = getattr(host, "_INTERNAL_SERVICE_KEY", None) or os.environ.get(
        "INTERNAL_SERVICE_KEY", ""
    )
    supplied = (
        (headers.get("X-Internal-Service-Key") or "") if headers is not None else ""
    )
    return bool(
        key and hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8"))
    )


def _internal_allowed(route: PostRoute, requested_id: str) -> bool:
    host, handler = route.host, route.handler
    if not any(
        v in host.INTERNAL_MODEL_IDS
        for v in (route.raw_model, requested_id, route.model_id)
    ):
        return True
    if has_valid_internal_service_key(host, handler.headers):
        return True
    handler._reject(
        403,
        "internal_model_forbidden",
        "Model reserved for internal review",
        "unknown",
        route.model_len,
    )
    return False


def _penalty_allowed(route: PostRoute, requested_id: str) -> bool:
    if try_allow_interactive(route, "penalty"):
        return True
    sq_allowed = aggregate_route_allowed(route, requested_id)
    if sq_allowed is not None:
        return sq_allowed
    tracker, model_key = route.host._PENALTY_TRACKER, route.model_id.strip().lower()
    stat = tracker.get_model_status(model_key)
    if not stat["is_penalized"] or allow_probe_for_request(
        tracker, model_key, stat, current_request_id.get(None)
    ):
        return True
    retry_after = retry_after_header_seconds(stat)
    route.handler._send(
        503,
        {
            "error": {
                "message": f"Model '{requested_id}' is temporarily penalized due to start failures. Cooldown active for {retry_after}s.",
                "type": "model_penalized",
                "code": 503,
                "penalized_until": int(stat["penalized_until"]),
            }
        },
        extra_headers={"Retry-After": str(retry_after)},
    )
    return False


def _provider_allowed(route: PostRoute) -> bool:
    provider_id = route.ingress.provider_id
    if provider_id is None:
        return True
    host = route.host
    published = host._get_published_models()
    lookup_id = route.model_id
    if lookup_id not in published:
        alias = host._resolve_model_alias(lookup_id, published)
        if alias is None:
            route.handler._reject(
                404,
                "model_not_found",
                "model is not in the catalogue",
                "unknown",
                route.model_len,
            )
            return False
        lookup_id = alias[0] if isinstance(alias, (tuple, list)) else alias
    adapter, model = published[lookup_id]
    fallback = getattr(model, "owned_by", "") or (
        model.get("owned_by", "") if isinstance(model, dict) else ""
    )
    owner = getattr(adapter, "owned_by", "") if adapter is not None else fallback
    allowed = host.PROVIDER_SCOPES[provider_id]
    if owner in ((allowed,) if isinstance(allowed, str) else allowed):
        return True
    routing = route.model.get("routing") if isinstance(route.model, Mapping) else None
    routes = routing.get("routes") if isinstance(routing, Mapping) else None
    if isinstance(routes, list) and routes:
        raw_backends = getattr(host, "BACKENDS", None)
        route_backends = (
            raw_backends if callable(getattr(raw_backends, "get", None)) else None
        )
        for item in routes:
            if isinstance(item, Mapping) and backend_matches_provider(
                str(item.get("backend") or ""),
                provider_id,
                host.PROVIDER_SCOPES,
                route_backends,
            ):
                return True
    route.handler._reply_error(
        400,
        f"Model '{route.raw_model}' is not available for provider '{provider_id}'",
        code="model_not_in_provider_scope",
    )
    return False


def _auth_allowed(route: PostRoute) -> bool:
    if route.host._auth_ok(route.handler) or route.ingress.deferred_passthrough_auth:
        return True
    route.handler._reject(
        401,
        "unauthorized",
        "invalid or missing credentials",
        "unknown",
        route.model_len,
    )
    return False


def _request_allowed(route: PostRoute, requested_id: str) -> bool:
    return all(
        step()
        for step in (
            lambda: _auth_allowed(route),
            lambda: _internal_allowed(route, requested_id),
            lambda: _penalty_allowed(route, requested_id),
            lambda: _provider_allowed(route),
            lambda: (
                requested_id == route.model_id or _notes_allow(route, route.model_id)
            ),
            lambda: native_effort(route) is not None,
        )
    )
