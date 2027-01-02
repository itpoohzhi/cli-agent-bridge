"""Выбор живого маршрута/адаптера кандидата для HTTP fallback-цепочек."""

from __future__ import annotations

import hmac
import inspect
import math
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from core.quota_fallback_dispatch import CandidateSkippedError, Payload
from core.routing_backup_order import build_backup_rank
from core.routing_weights_runtime import effective_model_routing


@dataclass(frozen=True, slots=True)
class SelectedFallbackRoute:
    """Выбранный живой маршрут кандидата и объединённые метаданные модели."""

    adapter: Any
    model_entry: dict[str, Any]
    is_primary: bool


def accepts_transport(fn: Callable[..., Any]) -> bool:
    """Проверяет, объявляет ли callback явный именованный параметр transport."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    param = params.get("transport")
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _check_model_gates(host: Any, handler: Any, model: str) -> None:
    key = getattr(host, "_INTERNAL_SERVICE_KEY", "") or os.environ.get("INTERNAL_SERVICE_KEY", "")
    if key and model in getattr(host, "INTERNAL_MODEL_IDS", ()):
        if not hmac.compare_digest(str(handler.headers.get("X-Internal-Service-Key") or ""), key):
            raise PermissionError("fallback candidate is reserved")
    if handler.headers.get("X-Bypass-Model-Filter") != "1" and host._MODEL_NOTES_FILTER.is_blocked(model):
        raise CandidateSkippedError("notes_blocked")
    if host._quarantine_denial(model, handler.headers.get("X-Subagent-Id")) is not None:
        raise PermissionError("fallback candidate is quarantined")


def _model_entry(host: Any, model: str) -> dict[str, Any]:
    fleet = getattr(host, "FLEET", None)
    models = fleet.get("models") if isinstance(fleet, Mapping) else None
    entry = models.get(model) if isinstance(models, Mapping) else None
    return dict(entry) if isinstance(entry, Mapping) else {}


def _route_sort_key(
    item: tuple[int, Mapping[str, Any]], backup_rank: Mapping[str, int] | None = None
) -> tuple[int, float, float, int]:
    idx, route = item
    rw, rp = route.get("weight", 0), route.get("priority", 0)
    weight = float(rw) if isinstance(rw, (int, float)) and not isinstance(rw, bool) else 0.0
    prio = float(rp) if isinstance(rp, (int, float)) and not isinstance(rp, bool) else 0.0
    if weight > 0:
        return (0, -weight, prio, idx)
    if backup_rank:
        rank = float(backup_rank.get(str(route.get("backend") or "").strip(), len(backup_rank)))
        return (1, rank, prio, idx)
    return (1, 0.0, prio, idx)


def _resolve_routing(model: str, model_entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    raw = model_entry.get("routing")
    if not isinstance(raw, Mapping) or not isinstance(raw.get("routes"), list):
        return None
    try:
        resolved = effective_model_routing(model, model_entry)
    except Exception:  # noqa: BLE001
        return raw
    return resolved if isinstance(resolved, Mapping) else raw


def _sorted_routes(model: str, model_entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    routing = _resolve_routing(model, model_entry)
    routes = routing.get("routes") if routing is not None else None
    if not isinstance(routes, list):
        return []
    backup_rank = build_backup_rank(routing)
    valid = [(i, r) for i, r in enumerate(routes) if isinstance(r, Mapping) and str(r.get("backend") or "").strip()]
    return [route for _, route in sorted(valid, key=lambda item: _route_sort_key(item, backup_rank))]


def _append_route_adapters(
    backends: Any, routes: list[Mapping[str, Any]], seen: set[str], primary_backend: str | None
) -> list[tuple[Any, Mapping[str, Any] | None, bool]]:
    get_backend = getattr(backends, "get", None)
    if not callable(get_backend):
        return []
    extra: list[tuple[Any, Mapping[str, Any] | None, bool]] = []
    for route in routes:
        bid = str(route.get("backend") or "").strip()
        if not bid or bid in seen:
            continue
        seen.add(bid)
        if (adapter := get_backend(bid)) is not None:
            extra.append((adapter, route, bid == primary_backend))
    return extra


def _ordered_candidates(
    host: Any, model: str, model_entry: Mapping[str, Any]
) -> list[tuple[Any, Mapping[str, Any] | None, bool]]:
    primary = host.BACKENDS.adapter_for_model(model)
    raw_pid = getattr(primary, "id", None)
    primary_backend = raw_pid if isinstance(raw_pid, str) and raw_pid else None
    routes = _sorted_routes(model, model_entry)
    ordered: list[tuple[Any, Mapping[str, Any] | None, bool]] = []
    seen: set[str] = set()
    if primary is not None:
        ordered.append((primary, next((r for r in routes if r.get("backend") == primary_backend), None), True))
        if primary_backend:
            seen.add(primary_backend)
    ordered.extend(_append_route_adapters(host.BACKENDS, routes, seen, primary_backend))
    return ordered


def _is_usable_adapter(adapter: Any) -> bool:
    if adapter is None or not callable(getattr(adapter, "handle", None)):
        return False
    cfg = getattr(adapter, "config", None)
    return bool(cfg.get("enabled", True)) if isinstance(cfg, Mapping) else True


def _in_provider_scope(host: Any, adapter: Any, scope: str | None) -> bool:
    if scope is None:
        return True
    scopes = getattr(host, "PROVIDER_SCOPES", None)
    owner = scopes.get(scope) if isinstance(scopes, Mapping) else None
    if owner is None:
        return True
    allowed = (owner,) if isinstance(owner, str) else tuple(owner) if isinstance(owner, Iterable) else ()
    return getattr(adapter, "owned_by", None) in allowed


def _status_for_adapter(host: Any, model: str, adapter: Any) -> Mapping[str, Any]:
    getter = host._PENALTY_TRACKER.get_model_status
    aid = getattr(adapter, "id", None)
    status = getter(model, transport=aid) if isinstance(aid, str) and aid and accepts_transport(getter) else getter(model)
    return status if isinstance(status, Mapping) else {}


def _cooldown_seconds(status: Mapping[str, Any]) -> float | None:
    for key in ("retry_after_s", "remaining_cooldown", "remaining_s", "remaining_seconds"):
        raw = status.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)) and float(raw) > 0:
            return float(raw)
    return None


def _merge_route_entry(model_entry: Mapping[str, Any], route: Mapping[str, Any] | None, bid: Any) -> dict[str, Any]:
    merged = dict(model_entry)
    if isinstance(bid, str) and bid:
        merged["backend"] = bid
    if route is not None:
        if isinstance(route.get("params"), Mapping):
            merged["params"] = dict(route["params"])
        for key in ("upstream_model", "max_tokens"):
            if (val := route.get(key)) is not None:
                merged[key] = val
    return merged


def select_fallback_route(
    host: Any, handler: Any, request: Payload, scope: str | None
) -> SelectedFallbackRoute:
    """Выбирает первый допустимый не-карантинный маршрут кандидата или бросает типизированный отказ."""
    model = str(request["model"])
    _check_model_gates(host, handler, model)
    model_entry = _model_entry(host, model)
    penalized, scope_denied, cooldowns = False, False, []
    for adapter, route, is_primary in _ordered_candidates(host, model, model_entry):
        if not _is_usable_adapter(adapter):
            continue
        if not _in_provider_scope(host, adapter, scope):
            scope_denied = True
            continue
        status = _status_for_adapter(host, model, adapter)
        if bool(status.get("is_penalized")):
            penalized = True
            if (cooldown := _cooldown_seconds(status)) is not None:
                cooldowns.append(cooldown)
            continue
        return SelectedFallbackRoute(adapter, _merge_route_entry(model_entry, route, getattr(adapter, "id", None)), is_primary)
    if penalized:
        raise CandidateSkippedError("penalized", retry_after_s=min(cooldowns) if cooldowns else None)
    if scope_denied:
        raise PermissionError("fallback candidate is outside provider scope")
    raise CandidateSkippedError("no_http_transport")
