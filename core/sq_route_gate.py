from __future__ import annotations

import inspect
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from core.drain_policy import MIN_RETRY_AFTER_S
from core.provider_route_scope import backend_matches_provider
from core.refusal_policy import SQGateRefusal
from core.sq_types import PairKey

if TYPE_CHECKING:
    from core.http_post_routing import PostRoute
    from core.sq_composition import SlidingQuarantineRuntime
    from core.sq_episode_policy import EpisodeRecord
    from core.sq_types import ConfigSnapshot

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

def _supports_kwarg(fn: Callable[..., object], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    param = params.get(name)
    return (param is not None and param.kind in _EXTRA_HEADERS_KINDS) or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )

def _inspect_extra_headers(fn: Callable[..., object]) -> bool:
    return _supports_kwarg(fn, "extra_headers")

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

def _is_single_route_protected(
    runtime: SlidingQuarantineRuntime, route_count: int | None
) -> bool:
    enabled = getattr(runtime._config, "single_route_protection_enabled", False)
    return route_count is not None and route_count <= 1 and bool(enabled)

def _denied_snapshots(
    runtime: SlidingQuarantineRuntime,
    denied: list[PairKey],
) -> list[tuple[PairKey, EpisodeRecord]]:
    return [
        (pair, rec)
        for pair in denied
        if (rec := runtime.owner.snapshot(pair)) is not None
    ]

def _preflight_single_route(
    gate: Any,
    candidates: list[tuple[PairKey, EpisodeRecord]],
    now: float,
    config: ConfigSnapshot,
    ingress: object | None,
) -> tuple[bool, int | None]:
    can_eval = getattr(gate, "can_evaluate", None)
    if not callable(can_eval):
        return True, None
    check = cast(Callable[..., tuple[bool, int | None, bool]], can_eval)
    for pair, rec in candidates:
        allowed, retry_after, _ = check(rec, pair, now, config, ingress)
        if not allowed:
            return False, MIN_RETRY_AFTER_S if retry_after is None else retry_after
    return True, None

def _evaluate_single_route_denied(
    runtime: SlidingQuarantineRuntime,
    denied: list[PairKey],
    now: float,
    ingress: object | None,
) -> tuple[bool, int | None]:
    gate = getattr(runtime, "single_route_gate", None)
    if gate is None:
        return False, MIN_RETRY_AFTER_S
    candidates = _denied_snapshots(runtime, denied)
    allowed, retry_after = _preflight_single_route(
        gate, candidates, now, runtime._config, ingress
    )
    if not allowed:
        return False, retry_after
    mark = getattr(runtime.owner, "mark_probe_attempt", None)
    for pair, rec in candidates:
        allowed, retry_after, granted = gate.evaluate(
            rec, pair, now, runtime._config, ingress
        )
        if not allowed:
            return False, MIN_RETRY_AFTER_S if retry_after is None else retry_after
        if granted and callable(mark):
            mark(pair, now)
    return True, None

def _evaluate_pairs(
    runtime: SlidingQuarantineRuntime,
    model_id: str,
    transport_id: str | None,
    route_count: int | None = 1,
    *,
    ingress: object | None = None,
) -> tuple[bool, int | None]:
    """Сверяет истечения и решает допуск пар под блокировкой runtime."""
    with runtime._lock:
        now = time.time()
        if not runtime._reload(now):
            return True, None
        pairs = _collect_candidate_pairs(runtime, model_id, transport_id)
        epoch = runtime.epoch_owner.epoch
        for pair in pairs:
            if effects := runtime.owner.reconcile_expiries(now, epoch, pair):
                runtime._effects(effects, now)
        denied = [p for p in pairs if not runtime.owner.decide(p, now, epoch).allow]
        if not denied:
            return True, None
        if _is_single_route_protected(runtime, route_count):
            return _evaluate_single_route_denied(runtime, denied, now, ingress)
        return False, max(
            MIN_RETRY_AFTER_S, runtime.owner.min_review_after_s(denied, now)
        )

_DEFAULT_EVALUATE_PAIRS = _evaluate_pairs

def _call_evaluate_pairs(
    runtime: SlidingQuarantineRuntime,
    model_id: str,
    transport_id: str | None,
    route: PostRoute,
) -> tuple[bool, int | None]:
    rc = _available_route_count(route)
    fn = _evaluate_pairs
    if fn is _DEFAULT_EVALUATE_PAIRS or _supports_kwarg(fn, "ingress"):
        ingress = getattr(route, "ingress", None)
        return fn(runtime, model_id, transport_id, route_count=rc, ingress=ingress)
    return fn(runtime, model_id, transport_id, route_count=rc)

def _reject_quarantined(
    route: PostRoute,
    message: str,
    retry_after_s: int,
) -> bool:
    """Отклоняет запрос на SQ-гейте и пробрасывает заголовок Retry-After."""
    refusal = build_sq_gate_refusal(retry_after_s, message)
    headers = dict(refusal.response_headers)
    handler = getattr(route, "handler", None)
    if getattr(handler, "_transport_attempt", None) is not None:
        raise refusal  # Defer the client response until the route walk is exhausted.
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
    allowed, retry_after_s = _call_evaluate_pairs(runtime, route.model_id, None, route)
    if allowed:
        return True
    return _reject_quarantined(
        route,
        f"Model '{requested_id}' is temporarily quarantined",
        retry_after_s if retry_after_s is not None else MIN_RETRY_AFTER_S,
    )

def selected_pair_allowed(route: PostRoute) -> bool:
    """Проверяет фактический адаптер для канонического и провайдерного входа."""
    from core.sq_composition import get_runtime

    runtime = get_runtime()
    if not runtime.is_enabled():
        return True
    selected = route.host.BACKENDS.get(route.model["backend"])
    tid = getattr(selected, "id", None)
    allowed, retry_after_s = _call_evaluate_pairs(runtime, route.model_id, tid, route)
    if allowed:
        return True
    return _reject_quarantined(
        route,
        f"Model '{route.model_id}' is temporarily quarantined",
        retry_after_s if retry_after_s is not None else MIN_RETRY_AFTER_S,
    )


def emit_gated_route_failure(route: Any, error: Any, refusals: Any, skipped: Any, retry_after: int | None) -> None:
    """Сохраняет wire-ответ SQ после исчерпания маршрутов без раннего 503."""
    from core.route_failure_telemetry import emit_route_failure
    if isinstance(error, SQGateRefusal):
        _reject_quarantined(route, error.response_body.decode("utf-8"), int(dict(error.response_headers)["Retry-After"]))
    else:
        emit_route_failure(route, error, refusals, skipped, retry_after)
