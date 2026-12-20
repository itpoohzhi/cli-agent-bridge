"""Стендовые мутации каталога для passthrough-семантических сюитов single-bridge.

Single-bridge: agy в живом каталоге — резидентный kind: agy без base_url; сюиты,
тестирующие passthrough-механику (брейкеры, keepalive, атрибуцию, SSE), переводят
его синтетически в passthrough — по прецеденту droidify_raw_fleet (bridge_testlib).
"""

from __future__ import annotations

from typing import Any

AGY_SYNTHETIC_BASE_URL = "http://127.0.0.1:9887/v1"


def agy_synthetic_passthrough(data: dict[str, Any], base_url: str) -> None:
    """Перевести бэкенд agy в синтетический passthrough с заданным base_url."""
    entry = data["backends"]["agy"]
    entry["kind"] = "passthrough"
    entry["base_url"] = base_url
    entry.pop("api_key_env", None)


def synthetic_route_catalog() -> tuple[Any, Any]:
    """Каталог живого fleet.json с agy->passthrough и реестром адаптеров для route-фикстур."""
    import json

    import server
    from adapters import ADAPTER_KINDS
    from core.backend_adapter import AdapterRegistry

    data = json.loads((server.ROOT / "fleet.json").read_text())
    agy_synthetic_passthrough(data, AGY_SYNTHETIC_BASE_URL)
    catalog = server._build_catalog(data)
    return catalog, AdapterRegistry.from_fleet(catalog, ADAPTER_KINDS, lambda: catalog, server)
