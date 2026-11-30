from __future__ import annotations

import os
from typing import Final, Mapping

from core.routing_contract import ROUTING_ALGORITHM
from core.transport_routing import _ticket

CANARY_ALGORITHM: Final[str] = ROUTING_ALGORITHM


def in_canary(backend: str, model: str, seed: str, pct: int) -> bool:
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    domain = f"spi_v2|{backend}|{model}|{seed}".encode("utf-8")
    bucket = _ticket(domain, 0, 100)
    return bucket < pct


def canary_pct_from_env(env: Mapping[str, str] | None = None) -> int:
    source = os.environ if env is None else env
    try:
        pct = int(source.get("BRIDGE_SPI_V2_CANARY_PCT", "0").strip())
    except (TypeError, ValueError):
        pct = 0
    return max(0, min(100, pct))
