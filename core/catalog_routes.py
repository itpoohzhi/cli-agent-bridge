"""Чистая детерминированная компиляция маршрутов по входным DTO."""

from __future__ import annotations

import fnmatch as _fnmatch
import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict, cast

ROUTING_ALGORITHM = "weighted-sha256-v1"
DEFAULT_ROUTE_WEIGHT = 100
MAX_ROUTE_WEIGHT = 10_000


class RouteRecord(TypedDict):
    """Публичная запись маршрута без значений учётных данных."""

    route_id: str
    backend: str
    weight: int
    priority: int
    upstream_model: NotRequired[str]
    max_tokens: NotRequired[int]
    input: NotRequired[list[str]]


class RoutingDocument(TypedDict):
    """Закрытая routing metadata одной канонической модели."""

    algorithm: str
    enabled: bool
    catalog_hash: str
    legacy_backend: str
    disabled_backend: str
    routes: list[RouteRecord]


@dataclass(frozen=True, slots=True)
class RoutingConfig:
    """Отсутствующий вес сохраняет семантику старого манифеста."""

    weight: int | None = None

    def __post_init__(self) -> None:
        if self.weight is not None:
            _ = validate_weight(self.weight)

    @property
    def effective_weight(self) -> int:
        """Возвращает протокольный fallback, сохраняя явный ноль."""
        return DEFAULT_ROUTE_WEIGHT if self.weight is None else self.weight


def validate_weight(value: object) -> int:
    """Принимает только целое 0..10000, не bool, float или строку."""
    if type(value) is not int or not 0 <= value <= MAX_ROUTE_WEIGHT:
        raise ValueError("routing_weight_invalid")
    return value


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("routing_identifier_invalid")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("routing_identifier_invalid")
    return value


def _priority(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("routing_priority_invalid")
    return value


_ROUTE_REQUIRED_KEYS = frozenset({"route_id", "backend", "weight", "priority"})
_ROUTE_ALLOWED_KEYS = _ROUTE_REQUIRED_KEYS | {"upstream_model", "max_tokens", "input"}


def _positive_int(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("routing_max_tokens_invalid")
    return value


def _route_input(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("routing_input_invalid")
    try:
        return [_identifier(item) for item in cast(Sequence[object], value)]
    except ValueError as error:
        raise ValueError("routing_input_invalid") from error


def parse_route(raw: object) -> RouteRecord:
    """Проверяет полную запись маршрута без неявного приведения типов."""
    if not isinstance(raw, Mapping):
        raise ValueError("routing_route_invalid")
    keys = set(cast(Mapping[object, object], raw))
    if not (_ROUTE_REQUIRED_KEYS <= keys <= _ROUTE_ALLOWED_KEYS):
        raise ValueError("routing_route_invalid")
    record = RouteRecord(
        route_id=_identifier(raw["route_id"]),
        backend=_identifier(raw["backend"]),
        weight=validate_weight(raw["weight"]),
        priority=_priority(raw["priority"]),
    )
    if "upstream_model" in raw:
        record["upstream_model"] = _identifier(raw["upstream_model"])
    if "max_tokens" in raw:
        record["max_tokens"] = _positive_int(raw["max_tokens"])
    if "input" in raw:
        record["input"] = _route_input(raw["input"])
    return record


def parse_routes(raw: object) -> list[RouteRecord]:
    """Отклоняет весь набор при дубликате route_id либо backend."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("routing_routes_invalid")
    routes: list[RouteRecord] = []
    route_ids: set[str] = set()
    backends: set[str] = set()
    for item in cast(Sequence[object], raw):
        route = parse_route(item)
        if route["route_id"] in route_ids or route["backend"] in backends:
            raise ValueError("routing_route_duplicate")
        route_ids.add(route["route_id"])
        backends.add(route["backend"])
        routes.append(route)
    return sorted(routes, key=route_order_key)


def route_order_key(route: RouteRecord) -> tuple[str, str]:
    """Задаёт канонический порядок независимо от YAML/input order."""
    return route["route_id"], route["backend"]


def route_owner_key(route: RouteRecord) -> tuple[int, int, str]:
    """При равных весах выбирает меньшие priority и provider_id."""
    return -route["weight"], route["priority"], route["backend"]


def canonical_routes_bytes(routes: Sequence[RouteRecord]) -> bytes:
    """Канон hash-домена: UTF-8 JSON, без priority, резервов и LF."""
    active = [
        {
            "route_id": route["route_id"],
            "backend": route["backend"],
            "weight": route["weight"],
        }
        for route in sorted(routes, key=route_order_key)
        if route["weight"] > 0
    ]
    return json.dumps(
        active,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def routes_catalog_hash(routes: Sequence[RouteRecord]) -> str:
    """Вычисляет frozen hash объявленных положительных маршрутов."""
    return hashlib.sha256(canonical_routes_bytes(routes)).hexdigest()


class RoutingWeight(Protocol):
    """Минимальный вход веса без зависимости от manifest loader."""

    @property
    def weight(self) -> int | None: ...


class ProviderTransport(Protocol):
    """Компилятору достаточно признака исполняемого bridge-транспорта."""

    @property
    def bridge(self) -> object | None: ...


class RouteProvider(Protocol):
    """Read-only проекция провайдера, без импорта provider_manifest."""

    @property
    def provider_id(self) -> str: ...

    @property
    def enabled(self) -> bool: ...

    @property
    def priority(self) -> int: ...

    @property
    def transport(self) -> ProviderTransport: ...

    @property
    def routing(self) -> RoutingWeight: ...


def _model_override_fields(provider: RouteProvider, model_id: str | None) -> dict[str, object]:
    if not model_id:
        return {}
    overrides = cast(object, getattr(provider, "models_overrides", None))
    if not overrides:
        return {}
    if isinstance(overrides, Mapping):
        entry = cast(Mapping[str, object], overrides).get(model_id)
        if entry is None:
            return {}
        fields = cast(object, getattr(entry, "fields", None))
        if isinstance(fields, Mapping):
            return dict(cast(Mapping[str, object], fields))
        return dict(cast(Mapping[str, object], entry)) if isinstance(entry, Mapping) else {}
    merged: dict[str, object] = {}
    for rule in cast(Iterable[object], overrides):
        matcher = getattr(rule, "matches", None)
        if callable(matcher):
            matched = bool(matcher(model_id))
        else:
            pattern = getattr(rule, "pattern", None) or getattr(rule, "model_id", None)
            matched = pattern == model_id or (
                isinstance(pattern, str) and _fnmatch.fnmatchcase(model_id, pattern)
            )
        if matched:
            fields = getattr(rule, "fields", None)
            if isinstance(fields, Mapping):
                merged.update(cast(Mapping[str, object], fields))
    return merged


def provider_routing(
    provider: RouteProvider, model_id: str | None = None
) -> RoutingConfig:
    """Поддерживает старый DTO без routing, но не маскирует плохой вес."""
    fields = _model_override_fields(provider, model_id)
    if "route_weight" in fields:
        return RoutingConfig(cast(int | None, fields["route_weight"]))
    declared: RoutingWeight = getattr(provider, "routing", RoutingConfig())
    return RoutingConfig(declared.weight)


def _provider_priority(provider: RouteProvider, model_id: str | None = None) -> int:
    fields = _model_override_fields(provider, model_id)
    raw = fields.get("route_priority")
    if raw is not None:
        return int(cast(int | str, raw))
    return provider.priority


def provider_route(provider: RouteProvider, model_id: str | None = None) -> RouteRecord:
    """Сохраняет backend как идентификатор слота, не включая секреты в metadata."""
    payload: dict[str, object] = {
        "route_id": provider.provider_id,
        "backend": provider.provider_id,
        "weight": provider_routing(provider, model_id).effective_weight,
        "priority": _provider_priority(provider, model_id),
    }
    fields = _model_override_fields(provider, model_id)
    upstream = fields.get("upstream_model")
    if isinstance(upstream, str) and upstream.strip():
        payload["upstream_model"] = upstream.strip()
    max_tok = fields.get("max_tokens")
    if type(max_tok) is int and max_tok > 0:
        payload["max_tokens"] = max_tok
    raw_input = fields.get("input")
    if isinstance(raw_input, (list, tuple)) and raw_input and all(
        isinstance(item, str) for item in cast(Sequence[object], raw_input)
    ):
        payload["input"] = [str(item) for item in cast(Sequence[str], raw_input)]
    return parse_route(payload)


def compile_model_routing(
    providers: Iterable[RouteProvider],
    legacy_backend: str,
    model_id: str | None = None,
) -> RoutingDocument:
    """Компилирует owner и route-set исполнимых провайдеров одной модели."""
    eligible = tuple(provider for provider in providers
                     if provider.enabled and provider.transport.bridge is not None)
    routes = parse_routes([provider_route(provider, model_id) for provider in eligible])
    if not routes:
        raise ValueError("routing_routes_empty")
    if any(item.lower() == "image" for route in routes for item in route.get("input", ())):
        for route in routes:
            _ = route.setdefault("input", ["text"])
    owner = min(routes, key=route_owner_key)["backend"]
    backends = {route["backend"] for route in routes}
    disabled_backend = legacy_backend if legacy_backend in backends else owner
    return RoutingDocument(
        algorithm=ROUTING_ALGORITHM,
        enabled=any(provider_routing(p, model_id).weight is not None for p in eligible),
        catalog_hash=routes_catalog_hash(routes),
        legacy_backend=owner,
        disabled_backend=disabled_backend,
        routes=routes,
    )
