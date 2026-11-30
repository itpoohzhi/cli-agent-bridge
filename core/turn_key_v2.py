from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from core.receipt_v2 import domain_hash
from core.wave2_flags import FLAG_TURN_DEDUP_V2, resolved_mode

V2_PREFIX: Final[str] = "v2:"


def compute_turn_key_v2(payload: Mapping[str, Any]) -> str:
    return V2_PREFIX + domain_hash("turn_key", payload)


def resolve(
    legacy_key: str,
    payload: Mapping[str, Any] | None,
    mode: str | None = None,
) -> tuple[str, str | None]:
    eff_mode = resolved_mode(FLAG_TURN_DEDUP_V2) if mode is None else mode
    if eff_mode == "off":
        return legacy_key, None
    if payload is None:
        return legacy_key, None
    v2_key = compute_turn_key_v2(payload)
    if eff_mode == "shadow":
        return legacy_key, v2_key
    return v2_key, legacy_key
