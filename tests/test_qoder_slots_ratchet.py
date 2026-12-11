"""Единый потолок qoder-acp и сохранение понижающих настроек пула."""

from __future__ import annotations

from pathlib import Path

import yaml

from adapters.stdio_drivers.pool_slot_alignment import PROVIDER_ACTIVE_CAPS, align_pool_config
from core.session_plane.capabilities import DEFAULT_CAPABILITIES
from core.stdio_resident.config import StdioPoolConfig


def test_qoder_capacity_sources_and_clean_pool_agree() -> None:
    path = Path(__file__).resolve().parents[1] / "providers.d" / "qoder-acp.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    caps = DEFAULT_CAPABILITIES["qoder-acp"]
    assert manifest["limits"]["max_concurrent"] == caps.max_slots == PROVIDER_ACTIVE_CAPS["qoder-acp"] == 20
    assert caps.max_wait_queue == 40
    pool = align_pool_config("qoder-acp", StdioPoolConfig.from_env({}), {}, manifest)
    assert (pool.max_slots, pool.max_slots_per_principal, pool.max_ephemeral_slots) == (20, 20, 20)
    assert pool.max_total_slots == 20


def test_qoder_lower_env_overrides_remain_effective() -> None:
    env = {
        "BRIDGE_STDIO_MAX_SLOTS": "2",
        "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL": "1",
        "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS": "1",
    }
    original = StdioPoolConfig.from_env(env)
    pool = align_pool_config("qoder-acp", original, env)
    assert (pool.max_slots, pool.max_slots_per_principal, pool.max_ephemeral_slots) == (2, 1, 1)
    assert pool.max_total_slots == 20
    assert original.max_total_slots is None


def test_qoder_upper_overrides_are_clamped() -> None:
    env = dict.fromkeys((
        "BRIDGE_STDIO_MAX_SLOTS", "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL",
        "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS",
    ), "99")
    pool = align_pool_config(
        "qoder-acp", StdioPoolConfig(max_slots=99, max_slots_per_principal=99, max_ephemeral_slots=99), env,
    )
    assert (pool.max_slots, pool.max_slots_per_principal, pool.max_ephemeral_slots, pool.max_total_slots) == (20, 20, 20, 20)


def test_qoder_explicit_regular_limit_bounds_default_principal() -> None:
    env = {"BRIDGE_STDIO_MAX_SLOTS": "2"}
    pool = align_pool_config("qoder-acp", StdioPoolConfig.from_env(env), env)
    assert (pool.max_slots, pool.max_slots_per_principal, pool.max_ephemeral_slots, pool.max_total_slots) == (2, 2, 20, 20)
