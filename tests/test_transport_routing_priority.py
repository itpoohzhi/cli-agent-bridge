"""Тесты priority-тиров маршрутизации (AD-001, OPEN-07, IF-01, IF-02).

Допущение: структура fleet.json — models -> routing (список маршрутов либо
словарь с ключом routes); маршрут — dict с полями RouteSpec.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core import routing_contract as rc
from core import transport_routing as tr

_FLAG = "BRIDGE_ROUTING_PRIORITY_TIERS"
_FLEET = Path(__file__).resolve().parent.parent / "fleet.json"
_SEEDS = ("seed-a", "seed-b", "seed-c", "42")
_SUBAGENTS = ("sub-1", "sub-2", "sub-3")


def _spec(
    route_id: str, weight: int, priority: int, backend: str | None = None
) -> rc.RouteSpec:
    """Строит RouteSpec для теста."""
    return rc.RouteSpec(
        route_id=route_id,
        backend=backend or route_id,
        weight=weight,
        priority=priority,
    )


def _domain(seed: str, subagent_id: str) -> bytes:
    """Домен жеребьёвки из seed и subagent_id."""
    return f"{seed}:{subagent_id}".encode()


def _order(routes: list[rc.RouteSpec], seed: str, subagent_id: str) -> list[str]:
    """Полный порядок бэкендов для заданных маршрутов."""
    return list(tr.RouteDraw(routes, _domain(seed, subagent_id)))


def _fleet_models() -> dict[str, list[rc.RouteSpec]]:
    """Читает реальный fleet.json и возвращает маршруты моделей с routing."""
    data: Any = json.loads(_FLEET.read_text(encoding="utf-8"))
    models: Any = data.get("models", data) if isinstance(data, dict) else data
    items = models.items() if isinstance(models, dict) else (
        (m.get("id") or m.get("name"), m) for m in models
    )
    result: dict[str, list[rc.RouteSpec]] = {}
    for name, model in items:
        raw: Any = model.get("routing") if isinstance(model, dict) else None
        if isinstance(raw, dict):
            raw = raw.get("routes")
        if not raw:
            continue
        result[str(name)] = [
            rc.RouteSpec(
                route_id=str(r.get("route_id", r["backend"])),
                backend=str(r["backend"]),
                weight=int(r["weight"]),
                priority=int(r.get("priority", 0)),
                enabled=bool(r.get("enabled", True)),
            )
            for r in raw
        ]
    return result


def _has_tied_reserve_priorities(routes: list[rc.RouteSpec]) -> bool:
    """Проверяет наличие резервов с одинаковым priority."""
    seen: set[int] = set()
    for r in routes:
        if r.enabled and r.weight == 0:
            if r.priority in seen:
                return True
            seen.add(r.priority)
    return False


def test_golden_tiers_equal_v1_on_real_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """На моделях fleet.json Фаза A и состав тиров совпадают с v1; без ничьих в резервах — целиком."""
    models = _fleet_models()
    assert "kimi-k3.1-pro" in models
    assert "qwen4-max" in models
    for name, routes in models.items():
        tied_reserves = _has_tied_reserve_priorities(routes)
        for seed in _SEEDS:
            for sub in _SUBAGENTS:
                monkeypatch.setenv(_FLAG, "1")
                tiered = _order(routes, seed, sub)
                monkeypatch.setenv(_FLAG, "0")
                legacy = _order(routes, seed, sub)
                if not tied_reserves:
                    assert tiered == legacy, (name, seed, sub)
                else:
                    assert tiered[0] == legacy[0], (name, seed, sub)
                    assert set(tiered[1:]) == set(legacy[1:]), (name, seed, sub)


def test_kimi_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    """kimi-k3.1-pro: без neuralwatt остаются только dashscope-intl* резервы (weight=0), первым — priority=10."""
    monkeypatch.setenv(_FLAG, "1")
    routes = _fleet_models()["kimi-k3.1-pro"]
    enabled = [route for route in routes if route.enabled]
    weighted = [route for route in enabled if route.weight > 0]
    pool = weighted or enabled
    expected = min(pool, key=lambda route: (route.priority, route.route_id, route.backend)).backend
    for seed in _SEEDS:
        for sub in _SUBAGENTS:
            order = _order(routes, seed, sub)
            assert order[0] == expected
            assert order[1].startswith("dashscope-intl")


def test_qwen_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    """qwen4-max: dashscope-intl первым."""
    monkeypatch.setenv(_FLAG, "1")
    routes = _fleet_models()["qwen4-max"]
    for seed in _SEEDS:
        for sub in _SUBAGENTS:
            assert _order(routes, seed, sub)[0] == "dashscope-intl"


def test_tier_failover_without_neuralwatt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без neuralwatt в eligible первым идёт dashscope-intl (priority=10)."""
    monkeypatch.setenv(_FLAG, "1")
    routes = [r for r in _fleet_models()["kimi-k3.1-pro"] if r.backend != "neuralwatt"]
    for seed in _SEEDS:
        for sub in _SUBAGENTS:
            assert _order(routes, seed, sub)[0] == "dashscope-intl"


def test_phase_a_tiers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Оба маршрута priority=5 всегда раньше маршрута priority=10."""
    monkeypatch.setenv(_FLAG, "1")
    routes = [_spec("low", 100, 10), _spec("a5", 50, 5), _spec("b5", 50, 5)]
    for i in range(64):
        order = _order(routes, f"s{i}", f"u{i}")
        assert set(order[:2]) == {"a5", "b5"}
        assert order[2] == "low"


def test_phase_b_tiers_and_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Резервы одного тира перемешаны ~поровну, следующий тир всегда позже."""
    monkeypatch.setenv(_FLAG, "1")
    routes = [_spec("r1", 0, 10), _spec("r2", 0, 10), _spec("r3", 0, 20)]
    total = 256
    first_wins = 0
    for i in range(total):
        order = _order(routes, f"seed-{i}", f"sub-{i * 7}")
        assert order[2] == "r3"
        assert set(order[:2]) == {"r1", "r2"}
        first_wins += order[0] == "r1"
    assert abs(first_wins / total - 0.5) <= 0.1


def test_flag_off_keeps_legacy_reserve_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """При флаге 0 резервы идут по (priority, route_id, backend)."""
    monkeypatch.setenv(_FLAG, "0")
    routes = [
        _spec("z", 0, 10),
        _spec("a", 0, 10),
        _spec("m", 0, 5),
        _spec("b", 0, 20),
    ]
    for i in range(32):
        assert _order(routes, f"s{i}", "x") == ["m", "a", "z", "b"]
