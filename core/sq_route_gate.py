"""SQ-допуск для канонических моделей каталога и выбранных транспортных пар."""

from __future__ import annotations

import inspect
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from core.drain_policy import MIN_RETRY_AFTER_S
from core.provider_route_scope import backend_matches_provider
from core.refusal_policy import SQGateRefusal
from core.sq_types import PairKey

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.http_post_routing import PostRoute
    from core.sq_composition import SlidingQuarantineRuntime


_EXTRA_HEADERS_KINDS = (
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    inspect.Parameter.KEYWORD_ONLY,
)
_EXTRA_HEADERS_CACHE: dict[object, bool] = {}


def _route_item_backend(
    item: object,
    provider_id: str | None,
    scopes: Any,
    route_backends: Any,
) -> str | None:
    if not isinstance(item, Mapping):
        return None
    backend, weight = item.get("backend"), item.get("weight")
    if not isinstance(backend, str) or not backend.strip():
        return None
    if isinstance(weight, (int, float)) and weight <= 0:
        return None
    if provider_id is not None and provider_id in scopes:
        if not backend_matches_provider(backend, provider_id, scopes, route_backends):
            return None
    return backend


def _available_route_count(route: PostRoute) -> int:
    """Count distinct active backends available within this request's scope."""
    routing = route.model.get("routing") if isinstance(route.model, Mapping) else None
    routes = routing.get("routes") if isinstance(routing, Mapping) else None
    if isinstance(routes, list):
        provider_id = route.ingress.provider_id
        scopes = getattr(route.host, "PROVIDER_SCOPES", {})
        raw_backends = getattr(route.host, "BACKENDS", None)
        route_backends = (
            raw_backends if callable(getattr(raw_backends, "get", None)) else None
        )
        backends = {
            backend
            for item in routes
            if (
                backend := _route_item_backend(
                    item, provider_id, scopes, route_backends
                )
            )
            is not None
        }
        if backends:
            return len(backends)
    return int(bool(route.model))


def build_sq_gate_refusal(retry_after_s: int, message: str) -> SQGateRefusal:
    """Формирует локальный SQ-отказ с Retry-After без учёта в SQ-исходах."""
    headers = {"Retry-After": str(max(MIN_RETRY_AFTER_S, retry_after_s))}
    return SQGateRefusal(
        status_code=503,
        response_headers=headers,
        response_body=message,
        error_code="model_penalized",
        local_trusted=True,
    )


def _inspect_extra_headers(fn: Callable[..., object]) -> bool:
    """Инспектирует сигнатуру callable на поддержку именованного extra_headers."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    param = params.get("extra_headers")
    if param is not None and param.kind in _EXTRA_HEADERS_KINDS:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _supports_extra_headers(fn: Callable[..., object]) -> bool:
    """Проверяет поддержку именованного параметра extra_headers с мемоизацией."""
    key = getattr(fn, "__func__", fn)
    try:
        if key in _EXTRA_HEADERS_CACHE:
            return _EXTRA_HEADERS_CACHE[key]
    except TypeError:
        return _inspect_extra_headers(fn)
    supported = _inspect_extra_headers(fn)
    _EXTRA_HEADERS_CACHE[key] = supported
    return supported


def _collect_candidate_pairs(
    runtime: SlidingQuarantineRuntime,
    model_id: str,
    transport_id: str | None,
) -> list[PairKey]:
    aggregate = PairKey(model_id, "bridge")
    pairs = [aggregate] if runtime.owner.snapshot(aggregate) is not None else []
    if transport_id is not None:
        actual = PairKey(model_id, transport_id)
        if actual not in pairs:
            pairs.append(actual)
    return pairs


def _evaluate_pairs(
    runtime: SlidingQuarantineRuntime,
    model_id: str,
    transport_id: str | None,
    *,
    route_count: int | None = None,
) -> tuple[bool, int | None]:
    """Сверяет истечения и решает допуск пар под блокировкой runtime.

    Запись bridge служит только для совместимости. Её история изолирована
    от выборок и лимита допуска выбранного транспорта.
    """
    with runtime._lock:
        now = time.time()
        if not runtime._reload(now):
            return True, None
        pairs = _collect_candidate_pairs(runtime, model_id, transport_id)
        epoch = runtime.epoch_owner.epoch
        for pair in pairs:
            if effects := runtime.owner.reconcile_expiries(now, epoch, pair):
                runtime._effects(effects, now)
        if (
            runtime._config.single_route_protection_enabled
            and route_count is not None
            and route_count <= 1
        ):
            return True, None
        for pair in pairs:
            if not runtime.owner.decide(pair, now, epoch).allow:
                retry_after = max(
                    MIN_RETRY_AFTER_S, runtime.owner.min_review_after_s(pairs, now)
                )
                return False, retry_after
        return True, None


def _reject_quarantined(
    route: PostRoute,
    message: str,
    retry_after_s: int,
) -> bool:
    """Отклоняет запрос на SQ-гейте и пробрасывает заголовок Retry-After."""
    refusal = build_sq_gate_refusal(retry_after_s, message)
    headers = dict(refusal.response_headers)
    handler = getattr(route, "handler", None)
    reject_fn = getattr(handler, "_reject", None)
    if callable(reject_fn) and _supports_extra_headers(reject_fn):
        reject_fn(
            refusal.status_code,
            refusal.error_code,
            message,
            route.model_id,
            route.model_len,
            extra_headers=headers,
        )
        return False
    send_fn = getattr(handler, "_send", None)
    if callable(send_fn) and _supports_extra_headers(send_fn):
        send_fn(
            refusal.status_code,
            {
                "error": {
                    "message": message,
                    "type": refusal.error_code,
                    "code": refusal.error_code,
                }
            },
            extra_headers=headers,
        )
        return False
    raise RuntimeError(
        "SQ gate: handler supports neither _reject(..., extra_headers=...) "
        "nor _send(..., extra_headers=...); refusing to emit a headerless 503"
    )


def aggregate_route_allowed(route: PostRoute, requested_id: str) -> bool | None:
    """Проверяет существующую bridge-запись; None делегирует legacy-политике."""
    from core.sq_composition import get_runtime

    runtime = get_runtime()
    if not runtime.is_enabled():
        return None
    allowed, retry_after_s = _evaluate_pairs(
        runtime, route.model_id, None, route_count=_available_route_count(route)
    )
    if allowed:
        return True
    return _reject_quarantined(
        route,
        f"Model '{requested_id}' is temporarily quarantined",
        retry_after_s if retry_after_s is not None else MIN_RETRY_AFTER_S,
    )


def selected_pair_allowed(route: PostRoute) -> bool:
    """Проверяет фактический адаптер для канонического и провайдерного входа.

    Отказы идут по существующему HTTP-пути; транспорт не запускается и
    наблюдение сбоя при допуске не записывается.
    """
    from core.sq_composition import get_runtime

    runtime = get_runtime()
    if not runtime.is_enabled():
        return True
    selected = route.host.BACKENDS.get(route.model["backend"])
    transport_id = getattr(selected, "id", None)
    allowed, retry_after_s = _evaluate_pairs(
        runtime,
        route.model_id,
        transport_id,
        route_count=_available_route_count(route),
    )
    if allowed:
        return True
    return _reject_quarantined(
        route,
        f"Model '{route.model_id}' is temporarily quarantined",
        retry_after_s if retry_after_s is not None else MIN_RETRY_AFTER_S,
    )
