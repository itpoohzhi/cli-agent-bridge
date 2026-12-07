"""Provider ceilings, environment precedence, and Codex compatibility."""

from __future__ import annotations

import ast
import inspect
import sys
from dataclasses import replace
from unittest.mock import patch

import pytest

from adapters.stdio_drivers import pool_slot_alignment as alignment
from core.stdio_resident.config import StdioPoolConfig
from core.stdio_resident.process_pool import ResidentProcessPool, SlotLeaseTimeoutError
from core.stdio_resident.types import SlotAffinityKey


def test_capacity_tables_are_literal_dictionaries() -> None:
    tree = ast.parse(inspect.getsource(alignment))
    values = {
        node.target.id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and isinstance(node.value, ast.Dict)
    }
    assert values["PROVIDER_ACTIVE_CAPS"] == {"qoder-acp": 20}
    assert values["PROVIDER_EPHEMERAL_CAPS"] == {"qoder-acp": 1}


@pytest.mark.parametrize("raw", [None, True, False, 0, -1, "2", 2.5])
def test_invalid_active_caps_use_ceiling(raw: object) -> None:
    assert alignment.effective_active_cap("qoder-acp", {"max_concurrent": raw}) == 20


@pytest.mark.parametrize("cap, expected", [(1, 1), (2, 2), (3, 3), (4, 4), (20, 20), (99, 20)])
@pytest.mark.parametrize("nested", [False, True])
def test_active_caps(cap: int, expected: int, nested: bool) -> None:
    config = {"limits": {"max_concurrent": cap}} if nested else {"max_concurrent": cap}
    assert alignment.effective_active_cap("qoder-acp", config) == expected


def test_nested_limit_precedence_and_unknown_provider() -> None:
    config = {"limits": {"max_concurrent": 2}, "max_concurrent": 3}
    assert alignment.effective_active_cap("qoder-acp", config) == 2
    assert alignment.effective_active_cap("qoder-acp") == 20
    assert alignment.effective_active_cap("unknown", config) is None


def test_qoder_slots_and_input_immutability() -> None:
    original = StdioPoolConfig()
    result = alignment.align_pool_config("qoder-acp", original, {})
    assert (result.max_slots, result.max_slots_per_principal, result.max_ephemeral_slots) == (19, 19, 1)
    assert result.max_slots + result.max_ephemeral_slots == 20
    assert original == StdioPoolConfig()
    assert result is not original
    assert alignment.align_pool_config("unknown", original, {}) is original


@pytest.mark.parametrize("cap, regular", [(1, 1), (2, 1), (3, 2), (4, 3)])
def test_lower_yaml_limit(cap: int, regular: int) -> None:
    result = alignment.align_pool_config(
        "qoder-acp", StdioPoolConfig(), {}, {"limits": {"max_concurrent": cap}},
    )
    assert result.max_slots == regular
    assert result.max_slots_per_principal == regular
    assert result.max_ephemeral_slots == 1


@pytest.mark.parametrize(
    "name, field",
    [
        ("BRIDGE_STDIO_MAX_SLOTS", "max_slots"),
        ("BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL", "max_slots_per_principal"),
        ("BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS", "max_ephemeral_slots"),
    ],
)
def test_individual_env_overrides(name: str, field: str) -> None:
    original = StdioPoolConfig(max_slots=20, max_slots_per_principal=20, max_ephemeral_slots=20)
    result = alignment.align_pool_config("qoder-acp", original, {name: "20"})
    caps = {"max_slots": 19, "max_slots_per_principal": 19, "max_ephemeral_slots": 1}
    assert getattr(result, field) == caps[field]
    assert (result.max_slots, result.max_slots_per_principal, result.max_ephemeral_slots) == (19, 19, 1)
    assert result.max_slots + result.max_ephemeral_slots == 20


def test_all_overrides_preserve_identity_and_blank_is_unset() -> None:
    original = StdioPoolConfig(max_slots=2, max_slots_per_principal=2, max_ephemeral_slots=1)
    env = {
        "BRIDGE_STDIO_MAX_SLOTS": "2",
        "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL": "2",
        "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS": "1",
    }
    assert alignment.align_pool_config("qoder-acp", original, env) is original
    high = StdioPoolConfig(max_slots=20, max_slots_per_principal=20, max_ephemeral_slots=20)
    high_env = dict.fromkeys(env, "20")
    clamped = alignment.align_pool_config("qoder-acp", high, high_env)
    assert (clamped.max_slots, clamped.max_slots_per_principal, clamped.max_ephemeral_slots) == (19, 19, 1)
    assert clamped.max_slots + clamped.max_ephemeral_slots == 20
    assert alignment.align_pool_config(
        "qoder-acp", original, dict.fromkeys(env, " \t"),
    ).max_slots == 19


@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "codex_app_server_v2"])
def test_codex_dispatch_and_legacy_growth(protocol: str) -> None:
    original = StdioPoolConfig()
    with patch.object(alignment, "_is_codex_pool_unified_cap_enabled", return_value=False):
        result = alignment.align_pool_config(
            protocol, original, {}, {"limits": {"max_concurrent": 8}},
        )
        assert (result.max_slots, result.max_slots_per_principal) == (8, 8)
        assert result.max_ephemeral_slots == 8
        assert alignment.align_pool_config(
            protocol, original, {}, {"max_concurrent": 8},
        ) is original
        smaller = alignment.align_pool_config(
            protocol, original, {}, {"limits": {"max_concurrent": 2}},
        )
        assert (smaller.max_slots, smaller.max_ephemeral_slots) == (4, 2)


def test_codex_unified_total_cap_and_env_precedence() -> None:
    original = StdioPoolConfig(max_slots=6, max_ephemeral_slots=2)
    env = {"BRIDGE_CODEX_POOL_TOTAL_CAP": "3", "BRIDGE_STDIO_MAX_SLOTS": "6"}
    with patch.object(alignment, "_is_codex_pool_unified_cap_enabled", return_value=True):
        result = alignment.align_codex_v2_pool_slots(original, env, {"max_concurrent": 8})
    assert result.max_slots == 6
    assert result.max_slots_per_principal == 6
    assert result.max_ephemeral_slots == 3


@pytest.mark.parametrize("overflow_ephemeral", [False, True])
def test_real_qoder_pool_has_nineteen_regular_and_one_ephemeral_slot(
    tmp_path,
    overflow_ephemeral: bool,
) -> None:
    config = alignment.align_pool_config(
        "qoder-acp", StdioPoolConfig.from_env({}), {},
    )
    config = replace(config, lease_wait_s=0.1)
    pool = ResidentProcessPool(config)
    command = [sys.executable, "-c", "import time; time.sleep(5)"]

    def acquire(chat_key: str, ephemeral: bool):
        return pool.acquire(
            affinity_key=SlotAffinityKey(
                owner_hash="pool-alignment-principal",
                chat_key=chat_key,
                backend_id="qoder-acp",
                model="step-5",
                effort="low",
                cwd_norm=str(tmp_path),
            ),
            argv_builder=lambda: list(command),
            cwd=str(tmp_path),
            env={},
            is_ephemeral=ephemeral,
        )

    try:
        entries = [acquire(f"r-{index}", False) for index in range(19)]
        entries.append(acquire("e-0", True))
        assert len(entries) == 20
        assert len({entry.slot_id for entry in entries}) == 20
        with pytest.raises(SlotLeaseTimeoutError):
            acquire("e-1" if overflow_ephemeral else "r-19", overflow_ephemeral)
    finally:
        pool.shutdown()
