from __future__ import annotations

import inspect
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from core.drain_policy import MIN_RETRY_AFTER_S
from core.provider_route_scope import backend_matches_provider
from core.refusal_dispatch_policy import encode_sq_gate_refusal_wire, unpack_sq_gate_refusal_message
from core.refusal_policy import SQGateRefusal
from core.sq_http_boundary import (
    SQ_PERSISTENCE_ERRORS, SQ_STORAGE_BODY, SQ_STORAGE_RETRY_AFTER_S, SQ_STORAGE_UNAVAILABLE,
    handle_sq_http_error, is_commit_unknown, is_sq_boundary_error, log_sq_boundary_error,
)
from core.sq_types import HealthState, PairKey

if TYPE_CHECKING:
    from core.http_post_routing import PostRoute
    from core.sq_composition import SlidingQuarantineRuntime
    from core.sq_episode_policy import EpisodeRecord
    from core.sq_types import ConfigSnapshot

_EXTRA_HEADERS_KINDS = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
_EXTRA_HEADERS_CACHE: dict[object, bool] = {}

class _SQStorageRefusal(SQGateRefusal):
    cb_counts = False

def _route_item_backend(item: object, provider_id: str | None, scopes: Any, route_backends: Any) -> str | None:
    if not isinstance(item, Mapping):
        return None
    backend, weight = item.get("backend"), item.get("weight")
    if not isinstance(backend, str) or not backend.strip():
        return None
    if isinstance(weight, (int, float)) and weight <= 0:
        return None
    if provider_id is not None and provider_id in scopes and not backend_matches_provider(backend, provider_id, scopes, route_backends):
        return None
    return backend

def _available_route_count(route: PostRoute) -> int:
    """Count distinct active backends available within this request's scope."""
    routing = route.model.get("routing") if isinstance(route.model, Mapping) else None
    routes = routing.get("routes") if isinstance(routing, Mapping) else None
    if not isinstance(routes, list):
        return int(bool(route.model))
    provider_id = route.ingress.provider_id
    scopes = getattr(route.host, "PROVIDER_SCOPES", {})
    registry = getattr(route.host, "BACKENDS", None)
    route_backends = registry if callable(getattr(registry, "get", None)) else None
    backends = {b for item in routes if (b := _route_item_backend(item, provider_id, scopes, route_backends)) is not None}
    return len(backends) or int(bool(route.model))

def build_sq_gate_refusal(retry_after_s: int, message: str) -> SQGateRefusal:
    """Формирует локальный SQ-отказ с Retry-After без учёта в SQ-исходах."""
    return SQGateRefusal(status_code=503, response_headers={"Retry-After": str(max(MIN_RETRY_AFTER_S, retry_after_s))}, response_body=encode_sq_gate_refusal_wire(message, "model_penalized"), error_code="model_penalized", local_trusted=True)

def _supports_kwarg(fn: Callable[..., object], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    param = params.get(name)
    return (param is not None and param.kind in _EXTRA_HEADERS_KINDS) or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

def _supports_extra_headers(fn: Callable[..., object]) -> bool:
    """Проверяет поддержку именованного параметра extra_headers с мемоизацией."""
    key = getattr(fn, "__func__", fn)
    try:
        if key in _EXTRA_HEADERS_CACHE:
            return _EXTRA_HEADERS_CACHE[key]
    except TypeError:
        return _supports_kwarg(fn, "extra_headers")
    supported = _supports_kwarg(fn, "extra_headers")
    _EXTRA_HEADERS_CACHE[key] = supported
    return supported

def _collect_candidate_pairs(runtime: SlidingQuarantineRuntime, model_id: str, transport_id: str | None) -> list[PairKey]:
    aggregate = PairKey(model_id, "bridge")
    pairs = [aggregate] if runtime.owner.snapshot(aggregate) is not None else []
    if transport_id is not None:
        actual = PairKey(model_id, transport_id)
        if actual not in pairs:
            pairs.append(actual)
    return pairs

def _is_single_route_protected(runtime: SlidingQuarantineRuntime, route_count: int | None) -> bool:
    enabled = getattr(runtime._config, "single_route_protection_enabled", False)
    return route_count is not None and route_count <= 1 and bool(enabled)

def _quota_kwargs(fn: Callable[..., object], quota_rem: float, respect: bool) -> dict[str, object]:
    return {k: v for k, v in (("quota_remaining_s", quota_rem), ("respect_quota_signal", respect)) if _supports_kwarg(fn, k)}

def _safe_cache_remaining(cache: object | None, key: str, now: float | None = None) -> float:
    """Безопасно читает остаток квотного кэша."""
    if not callable(rem_fn := getattr(cache, "remaining_seconds_cached", None)):
        return 0.0
    try:
        val = float(cast(Callable[..., Any], rem_fn)(key) if now is None else cast(Callable[..., Any], rem_fn)(key, now))
    except Exception:
        return 0.0
    return max(0.0, val) if math.isfinite(val) else 0.0

def _effective_quota_remaining_s(runtime: SlidingQuarantineRuntime, model_id: str, transport_id: str | None, now: float, cache: object | None) -> float:
    """Возвращает остаток удержания по 429-квоте из кэша и записи."""
    if not getattr(runtime._config, "respect_quota_signal", True):
        return 0.0
    rec = runtime.owner.snapshot(PairKey(model_id, transport_id or "bridge"))
    hold_rem = max(0.0, float(getattr(rec, "quota_hold_until_s", 0.0) or 0.0) - now) if rec is not None and getattr(rec, "state", HealthState.LIVE) is not HealthState.LIVE else 0.0
    return max(_safe_cache_remaining(cache, f"{model_id}@{transport_id}", now) if transport_id else 0.0, hold_rem)

def _preflight_single_route(gate: Any, candidates: Sequence[tuple[PairKey, EpisodeRecord]], now: float, config: ConfigSnapshot, ingress: object | None, quota_rem: float = 0.0, respect: bool = True) -> tuple[bool, int | None]:
    can_eval = getattr(gate, "can_evaluate", None)
    if not callable(can_eval):
        return True, None
    check = cast(Callable[..., tuple[bool, int | None, bool]], can_eval)
    kw = _quota_kwargs(check, quota_rem, respect)
    for pair, rec in candidates:
        allowed, retry_after, _ = check(rec, pair, now, config, ingress, **kw)
        if not allowed:
            return False, MIN_RETRY_AFTER_S if retry_after is None else retry_after
    return True, None

def _evaluate_single_route_denied(runtime: SlidingQuarantineRuntime, denied: list[PairKey], now: float, ingress: object | None, quota_rem: float = 0.0) -> tuple[bool, int | None]:
    gate = getattr(runtime, "single_route_gate", None)
    if gate is None:
        return False, MIN_RETRY_AFTER_S
    candidates = [(pair, rec) for pair in denied if (rec := runtime.owner.snapshot(pair)) is not None]
    respect = bool(getattr(runtime._config, "respect_quota_signal", True))
    allowed, retry_after = _preflight_single_route(gate, candidates, now, runtime._config, ingress, quota_rem, respect)
    if not allowed:
        return False, retry_after
    mark = getattr(runtime.owner, "mark_probe_attempt", None)
    eval_kw = _quota_kwargs(gate.evaluate, quota_rem, respect)
    for pair, rec in candidates:
        allowed, retry_after, granted = gate.evaluate(rec, pair, now, runtime._config, ingress, **eval_kw)
        if not allowed:
            return False, MIN_RETRY_AFTER_S if retry_after is None else retry_after
        if granted and callable(mark):
            mark(pair, now)
    return True, None

def _storage_fail_closed(runtime: SlidingQuarantineRuntime, now: float) -> bool:
    effects = getattr(runtime, "effects", None)
    worker = effects.storage_worker if effects is not None else None
    return worker is not None and worker.is_fail_closed(now)

def _warm_live_fallback(runtime: SlidingQuarantineRuntime, pairs: list[PairKey], now: float, error: BaseException) -> bool:
    if not pairs or not isinstance(error, SQ_PERSISTENCE_ERRORS) or not runtime._restored or is_commit_unknown(error) or _storage_fail_closed(runtime, time.time()):
        return False
    epoch = runtime.epoch_owner.epoch
    for pair in pairs:
        record = runtime.owner.snapshot(pair)
        if record is None or record.epoch != epoch or record.state is not HealthState.LIVE:
            return False
        decision = runtime.owner.decide(pair, now, epoch)
        if not decision.allow or decision.state is not HealthState.LIVE or decision.reason == "disabled":
            return False
    log_sq_boundary_error(error, phase="route_gate_warm_live")
    return True

def _evaluate_pairs(runtime: SlidingQuarantineRuntime, model_id: str, transport_id: str | None, route_count: int | None = 1, *, ingress: object | None = None, quota_cache: object | None = None) -> tuple[bool, int | None]:
    """Сверяет истечения и решает допуск пар под блокировкой runtime."""
    with runtime._lock:
        now = time.time()
        denied_before = False
        try:
            if not runtime._reload(now):
                return True, None
            pairs = _collect_candidate_pairs(runtime, model_id, transport_id)
            epoch = runtime.epoch_owner.epoch
            denied_before = any(not runtime.owner.decide(pair, now, epoch).allow for pair in pairs)
            for pair in pairs:
                if effects := runtime.owner.reconcile_expiries(now, epoch, pair):
                    runtime._effects(effects, now)
        except SQ_PERSISTENCE_ERRORS as error:
            if not denied_before and _warm_live_fallback(runtime, _collect_candidate_pairs(runtime, model_id, transport_id), now, error):
                quota_rem = _effective_quota_remaining_s(runtime, model_id, transport_id, now, quota_cache)
                if quota_rem > 0.0 and getattr(runtime._config, "respect_quota_signal", True):
                    return False, max(MIN_RETRY_AFTER_S, math.ceil(quota_rem))
                return True, None
            raise
        if _storage_fail_closed(runtime, time.time()):
            raise RuntimeError("sq_storage_fail_closed")
        quota_rem = _effective_quota_remaining_s(runtime, model_id, transport_id, now, quota_cache)
        if quota_rem > 0.0 and getattr(runtime._config, "respect_quota_signal", True):
            return False, max(MIN_RETRY_AFTER_S, math.ceil(quota_rem))
        denied = [p for p in pairs if not runtime.owner.decide(p, now, epoch).allow]
        if not denied:
            return True, None
        if _is_single_route_protected(runtime, route_count):
            return _evaluate_single_route_denied(runtime, denied, now, ingress, quota_rem)
        return False, max(MIN_RETRY_AFTER_S, runtime.owner.min_review_after_s(denied, now))

_DEFAULT_EVALUATE_PAIRS = _evaluate_pairs

def _call_evaluate_pairs(runtime: SlidingQuarantineRuntime, model_id: str, transport_id: str | None, route: PostRoute) -> tuple[bool, int | None]:
    rc, fn = _available_route_count(route), _evaluate_pairs
    if fn is _DEFAULT_EVALUATE_PAIRS:
        cache = getattr(getattr(route, "host", None), "_QUOTA_CB_CACHE", None)
        return fn(runtime, model_id, transport_id, route_count=rc, ingress=getattr(route, "ingress", None), quota_cache=cache)
    kw: dict[str, Any] = {}
    if _supports_kwarg(fn, "ingress"):
        kw["ingress"] = getattr(route, "ingress", None)
    if _supports_kwarg(fn, "quota_cache"):
        kw["quota_cache"] = getattr(getattr(route, "host", None), "_QUOTA_CB_CACHE", None)
    return cast(Callable[..., tuple[bool, int | None]], fn)(runtime, model_id, transport_id, route_count=rc, **kw)

def _reject_quarantined(route: PostRoute, message: str, retry_after_s: int, *, allow_defer: bool = True) -> bool:
    """Отклоняет запрос на SQ-гейте и пробрасывает заголовок Retry-After."""
    refusal = build_sq_gate_refusal(retry_after_s, message)
    extra_headers = {k: v for k, v in refusal.response_headers if k.lower() not in ("content-type", "content-length")}
    handler = getattr(route, "handler", None)
    if allow_defer and getattr(handler, "_transport_attempt", None) is not None:
        raise refusal  # Defer the client response until the route walk is exhausted.
    reject_fn = getattr(handler, "_reject", None)
    if callable(reject_fn) and _supports_extra_headers(reject_fn):
        reject_fn(refusal.status_code, refusal.error_code, message, route.model_id, route.model_len, extra_headers=extra_headers)
        return False
    send_fn = getattr(handler, "_send", None)
    if callable(send_fn) and _supports_extra_headers(send_fn):
        payload = {"error": {"code": refusal.error_code, "type": refusal.error_code, "message": message}}
        send_fn(refusal.status_code, payload, extra_headers=extra_headers)
        return False
    raise RuntimeError("SQ gate: handler supports neither _reject(..., extra_headers=...) nor _send(..., extra_headers=...); refusing to emit a headerless 503")

def _transport_id(route: PostRoute, selected: bool) -> str | None:
    if not selected:
        return None
    adapter = route.host.BACKENDS.get(route.model["backend"])
    return getattr(adapter, "id", None)

def _route_gate(route: PostRoute, requested_id: str, *, selected: bool = False) -> bool | None:
    from core.sq_composition import get_runtime
    try:
        runtime = get_runtime()
        try:
            if not runtime.is_enabled():
                return None
        except SQ_PERSISTENCE_ERRORS as error:
            with runtime._lock:
                pairs = _collect_candidate_pairs(runtime, route.model_id, _transport_id(route, selected))
                if _warm_live_fallback(runtime, pairs, time.time(), error):
                    return True
            raise
        allowed, retry_after_s = _call_evaluate_pairs(runtime, route.model_id, _transport_id(route, selected), route)
    except Exception as error:
        if not is_sq_boundary_error(error):
            raise
        if getattr(route.handler, "_transport_attempt", None) is not None:
            raise _SQStorageRefusal(503, {"Retry-After": str(SQ_STORAGE_RETRY_AFTER_S), "Content-Type": "application/json"}, SQ_STORAGE_BODY, SQ_STORAGE_UNAVAILABLE) from error
        _ = handle_sq_http_error(route.handler, error, model_id=route.model_id, model_len=route.model_len)
        return False
    if allowed:
        return True
    return _reject_quarantined(route, f"Model '{requested_id}' is temporarily quarantined", retry_after_s if retry_after_s is not None else MIN_RETRY_AFTER_S)

def aggregate_route_allowed(route: PostRoute, requested_id: str) -> bool | None:
    """Проверяет существующую bridge-запись; None делегирует legacy-политике."""
    return _route_gate(route, requested_id)

def selected_pair_allowed(route: PostRoute) -> bool:
    """Проверяет фактический адаптер для канонического и провайдерного входа."""
    return _route_gate(route, route.model_id, selected=True) is not False

def sq_disabled_quota_allowed(route: PostRoute, transport: str | None) -> bool:
    """При выключенном SQ удерживает отказ по 429-кэшу."""
    if not transport:
        return True
    from core.sq_composition import get_runtime
    if get_runtime().is_enabled():
        return True
    if (rem := _safe_cache_remaining(getattr(route.host, "_QUOTA_CB_CACHE", None), f"{route.model_id}@{transport}")) > 0.0:
        ra = max(MIN_RETRY_AFTER_S, math.ceil(rem))
        from core.refusal_log import format_gate_refusal_fields
        fields = format_gate_refusal_fields(state="QUOTA_HOLD", backend=getattr(route, "model", {}).get("backend") if isinstance(getattr(route, "model", None), Mapping) else None,
            model=route.model_id, request_id=getattr(getattr(route, "handler", None), "_request_id", None) or getattr(getattr(route, "ingress", None), "request_id", None))
        logging.getLogger(__name__).warning("model_penalized: %s transport=%s retry_after=%s", fields, transport, ra)
        return _reject_quarantined(route, f"Model '{route.model_id}' temporarily penalized; retry after {ra}s", ra)
    return True

def emit_gated_route_failure(route: Any, error: Any, refusals: Any, skipped: Any, retry_after: int | None) -> None:
    """Сохраняет wire-ответ SQ после исчерпания маршрутов без раннего 503."""
    from core.route_failure_telemetry import emit_route_failure
    if isinstance(error, SQGateRefusal) and error.error_code == SQ_STORAGE_UNAVAILABLE:
        quota = next((ref for _, ref, _ in reversed(refusals + skipped) if ref.status_code == 429), None)
        cause = error.__cause__ or RuntimeError(SQ_STORAGE_UNAVAILABLE)
        if quota is not None:
            log_sq_boundary_error(cause, phase="route_gate_preserved_quota")
            emit_route_failure(route, quota, refusals, skipped, retry_after)
        else:
            _ = handle_sq_http_error(route.handler, cause, model_id=route.model_id, model_len=route.model_len)
    elif isinstance(error, SQGateRefusal):
        msg = unpack_sq_gate_refusal_message(error.response_body)
        _reject_quarantined(route, msg, int(dict(error.response_headers)["Retry-After"]), allow_defer=False)
    else:
        emit_route_failure(route, error, refusals, skipped, retry_after)
