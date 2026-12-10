"""Проверка квоты Muse и фильтрация доступных транспортов одного запроса."""

from __future__ import annotations

import copy
import os
import threading
from collections.abc import Mapping
from typing import Any, Final, Protocol

from core.muse_usage_client import MuseUsageClient, bg_refresh_enabled, hot_wait_timeout_s
from core.provider_route_scope import backend_matches_provider
from core.runtime_env import ConfigError, NumSpec, flag_enabled, parse_number
from core.zero_canon_routing import apply_filtered_routes

_MUSE_BACKEND: Final = "muse"
_MUSE_USAGE_FLAG: Final = "MUSE_USAGE_ROUTER_ENABLED"
_TRANSPORT_ROUTING_FLAG: Final = "BRIDGE_TRANSPORT_ROUTING_ENABLED"
_MUSE_USAGE_WAIT_DEFAULT_S: Final = 0.25
# Синхронный hot-path: ожидание квоты занимает не более одной секунды.
_MUSE_USAGE_WAIT_MAX_S: Final = 1.0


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

    def _get(self, host: Any) -> Any:
        if (client := getattr(host, "_MUSE_USAGE_CLIENT", None) or getattr(host, "muse_usage_client", None)) is not None:
            return client
        with self._lock:
            self._client = self._client or MuseUsageClient()
            return self._client

    def snapshot(self, host: Any) -> Any:
        client = self._get(host)
        if isinstance(client, MuseUsageClient):
            return client.get_snapshot(wait_timeout_s=_wait_timeout(host))
        return client.get_snapshot()


_MUSE_USAGE_GATE = _MuseUsageGate()


def warm_up_muse_usage(host: Any = None) -> None:
    """Безопасно прогревает кэш квоты Muse в фоне при старте сервера."""
    try:
        if bg_refresh_enabled() and isinstance(client := _MUSE_USAGE_GATE._get(host), MuseUsageClient):
            client.warm_up()
    except Exception:
        pass


def _wait_timeout(host: Any) -> float:
    name = "MUSE_USAGE_ROUTER_WAIT_S"
    default_wait = hot_wait_timeout_s()
    reader = getattr(host, "_env_float", None)
    raw = reader(name, default_wait) if callable(reader) else os.environ.get(name, "")
    try:
        return parse_number({name: str(raw)}, NumSpec((name,), default_wait, 0, _MUSE_USAGE_WAIT_MAX_S))
    except ConfigError:
        return default_wait


def _enabled(host: Any, name: str) -> bool:
    reader = getattr(host, "flag_enabled", None)
    return bool(reader(name) if callable(reader) else flag_enabled(name))


def _available(route: UsageRoute, item: Any) -> bool:
    """Исключает выключенные, отсутствующие и чужие провайдеру маршруты."""
    if not isinstance(item, dict) or item.get("enabled", True) is not True:
        return False
    backend = item.get("backend")
    if not isinstance(backend, str) or str(backend or "").strip().lower() == _MUSE_BACKEND:
        return False
    backends = getattr(route.host, "BACKENDS", None)
    adapter = backends.get(backend) if callable(getattr(backends, "get", None)) else None
    if adapter is None or getattr(adapter, "enabled", True) is not True:
        return False
    config = getattr(adapter, "config", {})
    if isinstance(config, Mapping) and config.get("enabled", True) is not True:
        return False
    return backend_matches_provider(backend, getattr(route.ingress, "provider_id", None),
                                    getattr(route.host, "PROVIDER_SCOPES", {}), backends)


def _failover(route: UsageRoute) -> bool:
    """Сохраняет нулевой вес резерва; общий RouteDraw допускает такие маршруты."""
    routing = route.model.get("routing")
    if (not _enabled(route.host, _TRANSPORT_ROUTING_FLAG) or not isinstance(routing, dict)
            or routing.get("enabled", True) is not True):
        return False
    routes = routing.get("routes")
    if not isinstance(routes, list):
        return False
    kept = [copy.deepcopy(item) for item in routes if _available(route, item)]
    if not kept or (chosen := apply_filtered_routes(route, routing, kept)) is None:
        return False
    # Согласуем локальную основу с finalize; Zero-Canon затем проверит все kept.
    selected = next((item for item in kept if item["backend"] == chosen), None)
    if selected is None:
        return False
    route.model["routing"]["legacy_backend"] = chosen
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
    if isinstance(routing, dict) and not _enabled(route.host, _TRANSPORT_ROUTING_FLAG):
        backend = routing.get("disabled_backend", backend)
    if str(backend or "").strip().lower() != _MUSE_BACKEND:
        return True
    try:
        if not _enabled(route.host, _MUSE_USAGE_FLAG):
            return True
        snapshot = _MUSE_USAGE_GATE.snapshot(route.host)
    except Exception:
        return True
    field = snapshot.get if isinstance(snapshot, Mapping) else lambda k, d=None: getattr(snapshot, k, d)
    if field("status") != "exhausted":
        return True
    try:
        if _failover(route):
            return True
    except Exception:
        pass
    route.handler._send(503, {"error": {"message": "Muse quota exhausted", "type": "muse_usage_exhausted", "code": 503, "reset_at": field("reset_at")}})
    return False

