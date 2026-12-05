"""Deterministic capacity and tier-protection regressions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.runtime_env import ConfigError
from core.stdio_resident import pool_tier_policy as policy
from core.stdio_resident import process_pool
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.types import SlotState


def entry(model: str, age: float = 0, busy: bool = False, owner: str = "a") -> Any:
    return SimpleNamespace(affinity_key=SimpleNamespace(model=model, owner_hash=owner),
                           last_used_mono=age, dead=False, is_ephemeral=False,
                           state=SlotState.BUSY if busy else SlotState.READY)


@pytest.mark.parametrize("model,tier", [
    ("haiku", 0), ("pro-mini", 0), ("proxy", 1), ("unknown-max", 1),
    ("", 1), ("opus", 2), ("pro", 2),
])
def test_classifier(model: str, tier: int) -> None:
    assert policy.classify_model_tier(model, {}) == tier
    assert policy.classify_model_tier("custom", {"BRIDGE_STDIO_POOL_FAST_TIER_TOKENS": "custom"}) == 0
    assert policy.classify_model_tier("claude-3-5-haiku", {"BRIDGE_STDIO_POOL_FAST_TIER_TOKENS": "claude-haiku"}) == 0
    assert policy.classify_model_tier("gpt-4o-mini", {"BRIDGE_STDIO_POOL_FAST_TIER_TOKENS": "gpt-4o-mini"}) == 0


@pytest.mark.parametrize("same_owner", [True, False])
def test_sequential_burst(same_owner: bool) -> None:
    warm = [entry("sonnet"), entry("opus")]
    slots = list(warm)
    for i in range(12):
        principal = slots if same_owner else [e for e in slots if e.affinity_key.owner_hash == "b"]
        room, victim = policy.plan_tier_eviction(slots, principal, "haiku", (10, 10, 2))
        if not room:
            assert victim is not None and victim not in warm
            slots.remove(victim)
        slots.append(entry("haiku", i + 1, owner="a" if same_owner else "b"))
    assert all(e in slots for e in warm)
    assert len(slots) == 10


@pytest.mark.parametrize("model", ["sonnet", "opus"])
def test_concurrent_fast_cap(model: str) -> None:
    warm = entry(model)
    slots = [warm, *[entry("haiku", i + 1, True) for i in range(8)]]
    assert policy.plan_tier_eviction(slots, slots, "haiku", (10, 10, 2)) == (False, None)
    slots[-1].state = SlotState.READY
    assert policy.plan_tier_eviction(slots, slots, "haiku", (10, 10, 2))[1] is slots[-1]


def test_tier_order_and_deadlock_fallback() -> None:
    premium, standard, fast = entry("opus"), entry("sonnet", 1), entry("haiku", 2)
    for model in ("sonnet", "opus"):
        assert policy.plan_tier_eviction([premium, standard, fast], [], model, (3, 3, 2))[1] is fast
        assert policy.plan_tier_eviction([premium, standard], [], model, (2, 2, 2))[1] is standard
    assert policy.plan_tier_eviction([premium], [premium], "haiku", (1, 1, 2))[1] is premium
    all_premium = [entry("opus", i) for i in range(3)]
    assert policy.plan_tier_eviction(all_premium, [], "haiku", (3, 3, 2))[1] is all_premium[0]
    assert policy.plan_tier_eviction(all_premium, [], "opus", (3, 3, 2))[1] is all_premium[0]
    assert policy.plan_tier_eviction([premium, standard], [], "haiku", (2, 2, 0))[1] is standard


def test_pool_legacy_and_protected(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = object.__new__(process_pool.ResidentProcessPool)
    pool._config = StdioPoolConfig(max_slots=2, high_tier_reserve_slots=1)
    warm, fast = entry("sonnet"), entry("haiku", 1)
    pool._slots = {"warm": warm, "fast": fast}
    closed: list[Any] = []

    def close(victim: Any, grace: float) -> None:
        closed.append(victim)
        pool._slots = {k: v for k, v in pool._slots.items() if v is not victim}

    monkeypatch.setattr(pool, "_close_slot", close)
    monkeypatch.setattr(process_pool, "is_stdio_pool_model_tier_protection_enabled", lambda: False)
    assert pool._try_make_room(fast.affinity_key, False)
    assert closed == [warm]
    pool._slots = {"warm": warm, "fast": fast}
    closed.clear()
    monkeypatch.setattr(process_pool, "is_stdio_pool_model_tier_protection_enabled", lambda: True)
    assert pool._try_make_room(fast.affinity_key, False)
    assert closed == [fast]
    pool._slots = {"warm": warm, "fast": fast}
    fast.state = SlotState.BUSY
    assert pool._try_make_room(fast.affinity_key, False) is False


def test_config_and_restartless_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert StdioPoolConfig.from_env({}) == StdioPoolConfig()
    key = "BRIDGE_STDIO_POOL_HIGH_TIER_RESERVE_SLOTS"
    for value in (0, 2, 63):
        assert StdioPoolConfig.from_env({key: str(value)}).high_tier_reserve_slots == value
    for value in ("-1", "64", "invalid"):
        with pytest.raises(ConfigError):
            StdioPoolConfig.from_env({key: value})
    flag = policy.STDIO_POOL_MODEL_TIER_PROTECTION_FLAG
    path = tmp_path / "dynamic_config.json"
    assert policy.is_stdio_pool_model_tier_protection_enabled({}, path) is False
    assert policy.is_stdio_pool_model_tier_protection_enabled({flag: "1"}, path) is True
    for i, enabled in enumerate((True, False, True)):
        path.write_text(json.dumps({flag: enabled}))
        os.utime(path, ns=(1_000_000_000 + i, 1_000_000_000 + i))
        assert policy.is_stdio_pool_model_tier_protection_enabled({flag: "0"}, path) is enabled
