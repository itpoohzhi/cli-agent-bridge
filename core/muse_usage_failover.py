"""Проверка квоты Muse и фильтрация доступных транспортов одного запроса."""

from __future__ import annotations

import copy
import os
import threading
from collections.abc import Mapping
from typing import Any, Protocol

from core.muse_usage_client import MuseUsageClient
from core.provider_route_scope import backend_matches_provider
from core.runtime_env import NumSpec, flag_enabled, parse_number
from core.zero_canon_routing import apply_filtered_routes

class UsageRoute(Protocol):
    """Минимальные порты запроса для квоты и области провайдера."""

    model: dict[str, Any]
    @property
    def host(self) -> Any: ...
    @property
    def handler(self) -> Any: ...
    @property
    def ingress(self) -> Any: ...
    @property
    def raw_model(self) -> object: ...


class _MuseUsageGate:
    """Единственный владелец ленивого клиента квоты с ограниченным ожиданием."""

    def __init__(self) -> None:
        self._client: MuseUsageClient | None = None
        self._lock = threading.Lock()

    def snapshot(self, host: Any) -> Any:
        client = getattr(host, "_MUSE_USAGE_CLIENT", None) or getattr(host, "muse_usage_client", None)
        if client is None:
            with self._lock:
                self._client = self._client or MuseUsageClient()
                client = self._client
        wait = parse_number(os.environ, NumSpec(("MUSE_USAGE_ROUTER_WAIT_S",), 0.25, 0, float("inf")))
        return client.get_snapshot(wait_timeout_s=wait) if isinstance(client, MuseUsageClient) else client.get_snapshot()


_MUSE_USAGE_GATE = _MuseUsageGate()


def _enabled(host: Any, name: str) -> bool:
    reader = getattr(host, "flag_enabled", None)
    return bool(reader(name) if callable(reader) else flag_enabled(name))


def _available(route: UsageRoute, item: Any) -> bool:
    """Исключает выключенные, отсутствующие и чужие провайдеру маршруты."""
    if not isinstance(item, dict) or item.get("enabled", True) is not True:
        return False
    backend = item.get("backend")
    if not isinstance(backend, str) or backend == "muse":
        return False
    backends = getattr(route.host, "BACKENDS", None)
    adapter = backends.get(backend) if callable(getattr(backends, "get", None)) else None
    if adapter is None or getattr(adapter, "enabled", True) is not True:
        return False
    config = getattr(adapter, "config", {})
    if isinstance(config, Mapping) and config.get("enabled", True) is not True:
        return False
    return backend_matches_provider(backend, route.ingress.provider_id,
                                    getattr(route.host, "PROVIDER_SCOPES", {}), backends)


def _failover(route: UsageRoute) -> bool:
    """Сохраняет нулевой вес резерва; общий RouteDraw допускает такие маршруты."""
    routing = route.model.get("routing")
    if not _enabled(route.host, "BRIDGE_TRANSPORT_ROUTING_ENABLED") or not isinstance(routing, dict):
        return False
    routes = routing.get("routes")
    if not isinstance(routes, list):
        return False
    kept = [copy.deepcopy(item) for item in routes if _available(route, item)]
    if not kept or (chosen := apply_filtered_routes(route, routing, kept)) is None:
        return False
    # Согласуем локальную основу с finalize; Zero-Canon затем проверит все kept.
    route.model["routing"]["legacy_backend"] = chosen
    selected = next(item for item in kept if item["backend"] == chosen)
    for key in ("upstream_model", "params"):
        route.model.pop(key, None)
    for key in ("upstream_model", "default_effort", "efforts", "context_window", "max_tokens", "input", "params"):
        if key in selected:
            route.model[key] = copy.deepcopy(selected[key])
    return True


def check_muse_usage_gate(route: UsageRoute) -> bool:
    """При исчерпании исключает Muse либо возвращает прежний точный ответ 503."""
    backend = route.model.get("backend")
    routing = route.model.get("routing")
    if isinstance(routing, dict) and not _enabled(route.host, "BRIDGE_TRANSPORT_ROUTING_ENABLED"):
        backend = routing.get("disabled_backend", backend)
    if str(backend or "").strip().lower() != "muse":
        return True
    try:
        if not _enabled(route.host, "MUSE_USAGE_ROUTER_ENABLED"):
            return True
        snapshot = _MUSE_USAGE_GATE.snapshot(route.host)
    except Exception:
        return True
    field = snapshot.get if isinstance(snapshot, Mapping) else lambda k, d=None: getattr(snapshot, k, d)
    if field("status") != "exhausted" or _failover(route):
        return True
    route.handler._send(503, {"error": {"message": "Muse quota exhausted", "type": "muse_usage_exhausted", "code": 503, "reset_at": field("reset_at")}})
    return False

