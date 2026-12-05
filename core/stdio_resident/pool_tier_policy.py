"""Agent-agnostic, deadlock-free tier ordering for resident capacity."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, Protocol, TypeVar

from core.stdio_resident.types import SlotAffinityKey, SlotState
from core.zero_canon_fs import read_gigarc_bool, resolve_hub_dynamic_config

STDIO_POOL_MODEL_TIER_PROTECTION_FLAG: Final[str] = (
    "BRIDGE_STDIO_POOL_MODEL_TIER_PROTECTION_ENABLED"
)


class TierEntry(Protocol):
    @property
    def affinity_key(self) -> SlotAffinityKey: ...
    @property
    def dead(self) -> bool: ...
    @property
    def state(self) -> SlotState: ...
    @property
    def last_used_mono(self) -> float: ...


_E = TypeVar("_E", bound=TierEntry)


def is_stdio_pool_model_tier_protection_enabled(
    environ: Mapping[str, str] | None = None, config_path: Path | None = None
) -> bool:
    path = config_path if config_path is not None else resolve_hub_dynamic_config(environ)
    return read_gigarc_bool(STDIO_POOL_MODEL_TIER_PROTECTION_FLAG, path,
                            environ=environ, default=False)


def classify_model_tier(model: str, environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    tokens = set(re.split(r"[^a-z0-9]+", model.lower())) - {""}
    fast = env.get("BRIDGE_STDIO_POOL_FAST_TIER_TOKENS", "haiku,mini,flash,nano,lite")
    premium = env.get("BRIDGE_STDIO_POOL_PREMIUM_TIER_TOKENS", "opus,pro")
    for tier, vocabulary in ((0, fast), (2, premium)):
        entries = (tuple(t for t in re.split(r"[^a-z0-9]+", item.strip().lower()) if t) for item in vocabulary.split(","))
        if any(entry_tokens and all(t in tokens for t in entry_tokens) for entry_tokens in entries):
            return tier
    return 1


def _tier_lru_ready(entries: Sequence[_E], max_tier: int | None = None) -> _E | None:
    ready = (e for e in entries if not e.dead and e.state is SlotState.READY
             and (max_tier is None or classify_model_tier(e.affinity_key.model) <= max_tier))
    return min(ready, key=lambda e: (classify_model_tier(e.affinity_key.model),
                                    e.last_used_mono), default=None)


def _fast_cap(capacity: int, reserve: int) -> int:
    return capacity - (min(reserve, capacity - 1) if capacity >= 2 else 0)


def _scope_victim(entries: Sequence[_E], capacity: int, reserve: int, tier: int) -> _E | None:
    if tier > 0:
        return _tier_lru_ready(entries)
    victim = _tier_lru_ready(entries, 0)
    higher = sum(classify_model_tier(e.affinity_key.model) > 0 for e in entries)
    effective_reserve = capacity - _fast_cap(capacity, reserve)
    if victim is None and higher > effective_reserve:
        return _tier_lru_ready(entries)
    return victim


def plan_tier_eviction(
    hot_slots: Sequence[_E], principal_slots: Sequence[_E], model: str,
    limits: tuple[int, int, int],
) -> tuple[bool, _E | None]:
    """Return room/victim using (global capacity, principal capacity, reserve)."""
    maximum, principal_limit, reserve = limits
    tier = classify_model_tier(model)
    if len(principal_slots) >= principal_limit:
        return False, _scope_victim(principal_slots, principal_limit, reserve, tier)
    if tier == 0:
        for entries, capacity in ((principal_slots, principal_limit), (hot_slots, maximum)):
            fast = [e for e in entries if classify_model_tier(e.affinity_key.model) == 0]
            if len(fast) >= _fast_cap(capacity, reserve):
                return False, _tier_lru_ready(fast)
    if len(hot_slots) < maximum:
        return True, None
    return False, _scope_victim(hot_slots, maximum, reserve, tier)
