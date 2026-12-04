"""Чистая ленивая перестановка маршрутов; seed и eligibility задаёт вызывающий."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import cast, override

import core.routing_contract as _contract
from core.runtime_env import DynamicFlagSource

_HASH_SPACE = 1 << 256
_UINT64_SPACE = 1 << 64
_COUNTER_BYTES = 8
_OVERRIDE_SOURCES: frozenset[object] = frozenset({"model-override", "provider-override"})

_ZERO_OVERRIDE_EXCLUDE = DynamicFlagSource(
    "BRIDGE_ROUTING_ZERO_WEIGHT_OVERRIDE_EXCLUDE", default=True
)
_PRIORITY_TIERS = DynamicFlagSource("BRIDGE_ROUTING_PRIORITY_TIERS", default=False)


def _uint64(value: int) -> bytes:
    """Отказывает до переполнения протокольного счётчика."""
    if not 0 <= value < _UINT64_SPACE:
        raise ValueError("routing_counter_overflow")
    return value.to_bytes(_COUNTER_BYTES, "big")


def _ticket(domain: bytes, round_no: int, total: int) -> int:
    """Выбирает unbiased ticket через SHA-256 rejection sampling."""
    if not 0 < total <= _HASH_SPACE:
        raise ValueError("routing_total_invalid")
    limit = _HASH_SPACE - _HASH_SPACE % total
    material = domain + _uint64(round_no)
    counter = 0
    while True:
        digest = hashlib.sha256(material + _uint64(counter)).digest()
        value = int.from_bytes(digest, "big")
        if value < limit:
            return value % total
        counter += 1


def _draw_index(routes: list[_contract.RouteSpec], domain: bytes, round_no: int) -> int:
    ticket = _ticket(domain, round_no, sum(route.weight for route in routes))
    for index, route in enumerate(routes):
        ticket -= route.weight
        if ticket < 0:
            return index
    raise ValueError("routing_ticket_out_of_range")


def _excluded_zero_override(route: _contract.RouteSpec) -> bool:
    """AD-009: явный операторский weight=0 полностью исключает маршрут."""
    return route.weight == 0 and route.params.get("weight_source") in _OVERRIDE_SOURCES


def _excluded_backends(routing: Mapping[str, object]) -> frozenset[str]:
    """AD-009: backend'ы с явным operator weight=0 из проекции weight_sources."""
    if not _ZERO_OVERRIDE_EXCLUDE.enabled(fallback=True):
        return frozenset()
    sources = routing.get("weight_sources")
    if not isinstance(sources, Mapping):
        return frozenset()
    view = cast(Mapping[str, object], sources)
    raw = routing.get("routes")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return frozenset()
    excluded: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        route = cast(Mapping[str, object], item)
        backend = route.get("backend")
        if (
            isinstance(backend, str)
            and route.get("weight") == 0
            and view.get(backend) in _OVERRIDE_SOURCES
        ):
            excluded.add(backend)
    return frozenset(excluded)


def _drawn_routes(
    routing: Mapping[str, object], excluded: frozenset[str]
) -> tuple[_contract.RouteSpec, ...]:
    """Parse-путь жеребьёвки без исключённых маршрутов; DTO остаётся строгим."""
    routes = _contract.parse_routes({"routing": routing})
    if not excluded:
        return routes
    return tuple(route for route in routes if route.backend not in excluded)


def _without_zero_override(
    snapshot: Iterable[_contract.RouteSpec],
) -> tuple[_contract.RouteSpec, ...]:
    """AD-009: убирает маршруты с явным операторским weight=0."""
    return tuple(r for r in snapshot if not _excluded_zero_override(r))


def _split_specs(
    routes: Iterable[_contract.RouteSpec],
) -> tuple[list[_contract.RouteSpec], list[_contract.RouteSpec]]:
    """Делит снимок на взвешенные маршруты (weight>0) и резервы (weight=0)."""
    snapshot = _contract.normalize_routes(routes)
    if _ZERO_OVERRIDE_EXCLUDE.enabled(fallback=True):
        snapshot = _without_zero_override(snapshot)
    remaining = [route for route in snapshot if route.enabled and route.weight > 0]
    reserves = [route for route in snapshot if route.enabled and route.weight == 0]
    return remaining, reserves


def _legacy_key(route: _contract.RouteSpec) -> tuple[int, str, str]:
    """Ключ порядка резервов v1: (priority, route_id, backend)."""
    return (route.priority, route.route_id, route.backend)


def _group_tiers(
    routes: Iterable[_contract.RouteSpec],
) -> list[list[_contract.RouteSpec]]:
    """Группирует маршруты в тиры по возрастанию priority."""
    tiers: dict[int, list[_contract.RouteSpec]] = {}
    for route in routes:
        tiers.setdefault(route.priority, []).append(route)
    return [tiers[priority] for priority in sorted(tiers)]


def _reserve_key(
    route: _contract.RouteSpec, domain: bytes
) -> tuple[bytes, str, str]:
    """Детерминированно-случайный ключ резерва внутри тира Фазы B."""
    payload = (
        domain
        + b"\x00"
        + route.route_id.encode("utf-8")
        + b"\x00"
        + route.backend.encode("utf-8")
    )
    return (hashlib.sha256(payload).digest(), route.route_id, route.backend)


def _reserve_order(
    reserves: list[_contract.RouteSpec], domain: bytes, tiered: bool
) -> tuple[str, ...]:
    """Порядок резервов: v1 без тиров либо тиры с хеш-перемешиванием внутри."""
    if not tiered:
        return tuple(route.backend for route in sorted(reserves, key=_legacy_key))
    ordered: list[str] = []
    for tier in _group_tiers(reserves):
        tier.sort(key=lambda route: _reserve_key(route, domain))
        ordered.extend(route.backend for route in tier)
    return tuple(ordered)


class RouteDraw(Iterator[str]):
    """Владеет остатком одной жеребьёвки; следующий SHA считается лишь по next."""

    def __init__(self, routes: Iterable[_contract.RouteSpec], domain: bytes) -> None:
        remaining, reserves = _split_specs(routes)
        tiered = _PRIORITY_TIERS.enabled(fallback=False)
        self._tiers: list[list[_contract.RouteSpec]] = (
            _group_tiers(remaining) if tiered else ([remaining] if remaining else [])
        )
        self._reserves: Iterator[str] = iter(_reserve_order(reserves, domain, tiered))
        self._domain: bytes = domain
        self._round_no: int = 0

    @override
    def __iter__(self) -> RouteDraw:
        return self

    @override
    def __next__(self) -> str:
        while self._tiers and not self._tiers[0]:
            _ = self._tiers.pop(0)
        if not self._tiers:
            return next(self._reserves)
        tier = self._tiers[0]
        index = _draw_index(tier, self._domain, self._round_no)
        winner = tier.pop(index)
        self._round_no += 1
        return winner.backend


def _disabled_order(
    model: Mapping[str, object], routing: Mapping[str, object]
) -> Iterator[str]:
    backend = routing.get(
        "disabled_backend", routing.get("legacy_backend", model.get("backend"))
    )
    if backend is None or backend == "":
        return iter(())
    return iter((_contract.required_text(backend),))


def route_order(
    model_id: str,
    model: Mapping[str, object],
    seed: str,
    subagent_id: str | None = None,
    eligible: Iterable[_contract.RouteSpec] | None = None,
) -> Iterator[str]:
    """Возвращает weighted draw, затем резервы, не меняя frozen catalog_hash.

    Schema/hash проверяются при загрузке каталога, eligibility снимок формируется
    до вызова. Kill-switch BRIDGE_ROUTING_ZERO_WEIGHT_OVERRIDE_EXCLUDE (AD-009)
    исключает operator weight=0; fleet weight=0 резервы всегда сохраняются.
    """
    routing = model.get("routing")
    if routing is None:
        return _disabled_order(model, {})
    if not isinstance(routing, Mapping):
        raise ValueError("routing_invalid")
    routing = cast(Mapping[str, object], routing)
    if routing.get("enabled") is not True:
        return _disabled_order(model, routing)
    if routing.get("algorithm") != _contract.ROUTING_ALGORITHM:
        raise ValueError("routing_algorithm_invalid")
    domain = _contract.canonical_json(
        [
            _contract.ROUTING_ALGORITHM,
            _contract.required_text(model_id),
            subagent_id or "",
            _contract.required_text(routing.get("catalog_hash")),
            _contract.required_text(seed),
        ]
    )
    excluded = _excluded_backends(routing)
    if eligible is not None:
        filtered = (r for r in eligible if r.backend not in excluded) if excluded else eligible
        return RouteDraw(filtered, domain)
    return RouteDraw(_drawn_routes(routing, excluded), domain)
