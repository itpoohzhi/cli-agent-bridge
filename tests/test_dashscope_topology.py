"""Тесты T-07 (AD-007 / OPEN-05 / Q-002): топология DashScope и cloudru в core/defaults.py.

Инварианты:
1. Все четыре DashScope-слота и ``cloudru`` маршрутизируются через :10830 с egress
   ``direct`` (не xray/proxy) и перечислены в tier2-узле ``georouter-10830``.
2. ``cloudru`` имеет явную собственную запись (не fallback ``cli:cloudru``),
   а env-override для ``dashscope-intl`` не меняет маршрут ``cloudru``.
3. env-переопределение топологии сильнее дефолтов core/defaults.py и не мутирует их.
4. Тесты герметичны: окружение и lru_cache контролируются, секреты не читаются.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import defaults, telemetry_hooks  # noqa: E402

DASHSCOPE_SLOTS = (
    "dashscope-intl",
    "dashscope-intl-k2",
    "dashscope-intl-k3",
    "dashscope-intl-k4",
)
CLOUDRU_BACKEND = "cloudru"
DASHSCOPE_TARGET = ":10830"
DASHSCOPE_EGRESS = "direct"
GEOROUTER_NODE_ID = "georouter-10830"
BACKEND_ENV = "BRIDGE_TELEMETRY_BACKEND_TOPOLOGY_JSON"
TIER_ENV = "BRIDGE_TELEMETRY_TOPOLOGY_JSON"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Изолирует окружение: без реальных ключей, HOME, topology-override и кэша."""
    for name in (BACKEND_ENV, TIER_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    telemetry_hooks._parse_backend_topology.cache_clear()


def _georouter_node() -> dict[str, Any]:
    nodes = defaults.BRIDGE_TELEMETRY_TOPOLOGY["tier2_l7_bridges"]["nodes"]
    matches = [n for n in nodes if n.get("id") == GEOROUTER_NODE_ID]
    assert len(matches) == 1, "tier2 должен содержать ровно один узел georouter-10830"
    return matches[0]


def _resolve_passthrough(slot: str) -> tuple[str, str]:
    """Вызывает реальный резолвер backend-топологии без устаревшего lru_cache."""
    telemetry_hooks._parse_backend_topology.cache_clear()
    return telemetry_hooks.resolve_backend_topology({}, slot, "passthrough")


@pytest.mark.parametrize("slot", DASHSCOPE_SLOTS)
def test_dashscope_slot_present_in_backend_topology(slot: str) -> None:
    assert slot in defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY


@pytest.mark.parametrize("slot", DASHSCOPE_SLOTS)
def test_dashscope_slot_routes_via_10830_direct(slot: str) -> None:
    entry = defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY.get(slot)
    assert entry is not None, f"{slot} отсутствует в BRIDGE_TELEMETRY_BACKEND_TOPOLOGY"
    target, egress = entry
    assert target == DASHSCOPE_TARGET
    assert egress == DASHSCOPE_EGRESS
    assert "xray" not in egress.lower()
    assert "proxy" not in egress.lower()
    assert ":108" not in egress, "direct egress не должен ссылаться на порт прокси"


def test_dashscope_slots_share_one_route() -> None:
    routes = {
        defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY.get(slot) for slot in DASHSCOPE_SLOTS
    }
    assert routes == {(DASHSCOPE_TARGET, DASHSCOPE_EGRESS)}


def test_georouter_tier2_node_lists_all_dashscope_slots_and_cloudru() -> None:
    node = _georouter_node()
    assert node["port"] == 10830
    backends = node["backends"]
    for slot in (*DASHSCOPE_SLOTS, CLOUDRU_BACKEND):
        assert slot in backends, f"{slot} не включён в tier2 georouter-10830"
    assert len(backends) == len(set(backends)), "дубликаты backends в georouter-10830"


def test_georouter_tier2_keeps_existing_backends() -> None:
    backends = _georouter_node()["backends"]
    for legacy in ("georouter", "litellm", "neuralwatt", "opencode-go"):
        assert legacy in backends


def test_existing_non_dashscope_routes_are_unchanged() -> None:
    topology = defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY
    assert topology["georouter"] == (":10830", ":10820 (xray SOCKS5)")
    assert topology["claude-p"] == ("stdio:claude-p", "direct")
    assert topology["agy"] == (":9887", ":10820 (xray SOCKS5)")


def test_cloudru_has_its_own_explicit_non_secret_route() -> None:
    entry = defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY.get(CLOUDRU_BACKEND)
    assert entry == (DASHSCOPE_TARGET, DASHSCOPE_EGRESS)
    blob = " ".join(entry).lower()
    for marker in ("key", "token", "secret", "bearer", "sk-"):
        assert marker not in blob
    assert CLOUDRU_BACKEND in _georouter_node()["backends"]
    resolved = _resolve_passthrough(CLOUDRU_BACKEND)
    assert resolved == (DASHSCOPE_TARGET, DASHSCOPE_EGRESS)
    assert resolved != (f"cli:{CLOUDRU_BACKEND}", DASHSCOPE_EGRESS)


def test_dashscope_env_override_does_not_change_cloudru(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        BACKEND_ENV,
        json.dumps({"dashscope-intl": [":19997", "dashscope-override-egress"]}),
    )
    assert _resolve_passthrough("dashscope-intl") == (
        ":19997",
        "dashscope-override-egress",
    )
    assert _resolve_passthrough(CLOUDRU_BACKEND) == (
        DASHSCOPE_TARGET,
        DASHSCOPE_EGRESS,
    )


def test_resolved_defaults_include_dashscope_and_cloudru_when_env_unset() -> None:
    for slot in (*DASHSCOPE_SLOTS, CLOUDRU_BACKEND):
        assert _resolve_passthrough(slot) == (DASHSCOPE_TARGET, DASHSCOPE_EGRESS)


@pytest.mark.parametrize("slot", ("dashscope-intl", "dashscope-intl-k2"))
def test_env_json_override_beats_defaults(
    monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    override = (":19999", f"fake-egress-{slot}")
    monkeypatch.setenv(BACKEND_ENV, json.dumps({slot: list(override)}))
    resolved = _resolve_passthrough(slot)
    assert resolved == override
    assert resolved != (DASHSCOPE_TARGET, DASHSCOPE_EGRESS)


def test_env_override_does_not_mutate_module_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = dict(defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY)
    monkeypatch.setenv(
        BACKEND_ENV, json.dumps({"dashscope-intl-k3": [":19998", "direct"]})
    )
    assert _resolve_passthrough("dashscope-intl-k3") == (":19998", "direct")
    assert dict(defaults.BRIDGE_TELEMETRY_BACKEND_TOPOLOGY) == before
