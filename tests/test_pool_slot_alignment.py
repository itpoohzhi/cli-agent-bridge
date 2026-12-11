"""Provider ceilings, environment precedence, and Codex compatibility."""

from __future__ import annotations

import ast
import inspect
import sys
from dataclasses import replace
from pathlib import Path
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
    assert values["PROVIDER_EPHEMERAL_CAPS"] == {"qoder-acp": 20}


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
    assert (result.max_slots, result.max_slots_per_principal, result.max_ephemeral_slots) == (20, 20, 20)
    assert result.max_total_slots == 20
    assert original == StdioPoolConfig()
    assert result is not original
    assert alignment.align_pool_config("unknown", original, {}) is original


@pytest.mark.parametrize("cap, regular, eph", [(1, 1, 1), (2, 2, 2), (3, 3, 3), (4, 4, 4)])
def test_lower_yaml_limit(cap: int, regular: int, eph: int) -> None:
    result = alignment.align_pool_config(
        "qoder-acp", StdioPoolConfig(), {}, {"limits": {"max_concurrent": cap}},
    )
    assert result.max_slots == regular
    assert result.max_slots_per_principal == regular
    assert result.max_ephemeral_slots == eph
    assert result.max_total_slots == cap


@pytest.mark.parametrize("target_cap", [1, 2, 3])
def test_small_target_shared_budget_invariant(target_cap: int) -> None:
    for provider_spec in ({}, {"limits": {"max_concurrent": target_cap}}):
        for env in ({}, {"BRIDGE_STDIO_MAX_SLOTS": str(target_cap)}):
            result = alignment.align_pool_config(
                "qoder-acp",
                StdioPoolConfig(max_slots=target_cap),
                env,
                provider_spec,
            )
            assert result.max_total_slots == (
                alignment.effective_active_cap("qoder-acp", provider_spec, env)
                or target_cap
            )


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
    caps = {"max_slots": 20, "max_slots_per_principal": 20, "max_ephemeral_slots": 20}
    assert getattr(result, field) == caps[field]
    assert (result.max_slots, result.max_slots_per_principal, result.max_ephemeral_slots) == (20, 20, 20)
    assert result.max_total_slots == 20


def test_all_overrides_preserve_limits_and_blank_is_unset() -> None:
    original = StdioPoolConfig(max_slots=2, max_slots_per_principal=2, max_ephemeral_slots=1)
    env = {
        "BRIDGE_STDIO_MAX_SLOTS": "2",
        "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL": "2",
        "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS": "1",
    }
    assert alignment.align_pool_config("qoder-acp", original, env) == replace(original, max_total_slots=20)
    high = StdioPoolConfig(max_slots=20, max_slots_per_principal=20, max_ephemeral_slots=20)
    high_env = dict.fromkeys(env, "20")
    clamped = alignment.align_pool_config("qoder-acp", high, high_env)
    assert (clamped.max_slots, clamped.max_slots_per_principal, clamped.max_ephemeral_slots) == (20, 20, 20)
    assert clamped.max_total_slots == 20
    assert alignment.align_pool_config(
        "qoder-acp", original, dict.fromkeys(env, " \t"),
    ).max_slots == 20


@pytest.mark.parametrize("protocol", ["codex-app-server-v2", "codex_app_server_v2"])
def test_codex_dispatch_and_legacy_growth(protocol: str) -> None:
    original = StdioPoolConfig()
    with patch.object(alignment, "_is_codex_pool_unified_cap_enabled", return_value=False):
        result = alignment.align_pool_config(
            protocol, original, {}, {"limits": {"max_concurrent": 8}},
        )
        assert (result.max_slots, result.max_slots_per_principal) == (8, 8)
        assert result.max_ephemeral_slots == 8
        assert result.max_total_slots is None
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


@pytest.mark.parametrize("regular_count", [0, 10, 20])
@pytest.mark.parametrize("overflow_ephemeral", [False, True])
def test_real_qoder_pool_shares_twenty_slots(
    tmp_path,
    overflow_ephemeral: bool,
    regular_count: int,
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
        entries = [acquire(f"r-{index}", False) for index in range(regular_count)]
        entries.extend(acquire(f"e-{index}", True) for index in range(20 - regular_count))
        assert len(pool._slots) == len(entries) == 20
        assert len({entry.slot_id for entry in entries}) == 20
        with pytest.raises(SlotLeaseTimeoutError):
            acquire("e-1" if overflow_ephemeral else "r-19", overflow_ephemeral)
    finally:
        pool.shutdown()


def test_declared_provider_ceilings(tmp_path: "Path") -> None:
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import (
        PROVIDER_ACTIVE_CAPS,
        _provider_ceiling,
        effective_active_cap,
    )
    from core.session_plane.capabilities import DEFAULT_CAPABILITIES

    config_path = Path(tmp_path) / "dynamic.json"
    config_path.write_text("{}", encoding="utf-8")
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path)}
    resident_count = 0
    for proto, cap in DEFAULT_CAPABILITIES.items():
        if cap.transport_class != "stdio_resident":
            continue
        resident_count += 1
        for provider_id in (proto, *cap.backend_ids):
            expected = PROVIDER_ACTIVE_CAPS.get(provider_id, cap.max_slots)
            assert _provider_ceiling(provider_id, env) == expected
            assert effective_active_cap(provider_id, env=env) == expected
            assert effective_active_cap(
                provider_id, {"limits": {"max_concurrent": 1}}, env,
            ) == min(expected, 1)
            assert effective_active_cap(
                provider_id, {"max_concurrent": expected + 1}, env,
            ) == expected
    assert resident_count > 0
    assert _provider_ceiling("__unknown_provider__", env) is None


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_dynamic_provider_ceiling_clamp(tmp_path: "Path", enabled: str) -> None:
    import json
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import (
        _provider_ceiling,
        align_pool_config,
        effective_active_cap,
    )
    from core.stdio_resident.config import StdioPoolConfig

    config_path = Path(tmp_path) / "dynamic.json"
    config_path.write_text(
        json.dumps({"provider_ceilings": {"test-resident": 3}}),
        encoding="utf-8",
    )
    env = {
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path),
        "BRIDGE_PROVIDER_CEILING_CLAMP_ENABLED": enabled,
        "BRIDGE_STDIO_MAX_SLOTS": "10",
        "BRIDGE_STDIO_MAX_SLOTS_PER_PRINCIPAL": "10",
        "BRIDGE_STDIO_MAX_EPHEMERAL_SLOTS": "10",
    }
    original = StdioPoolConfig(
        max_slots=10, max_slots_per_principal=10, max_ephemeral_slots=10,
    )
    assert _provider_ceiling("test-resident", env) == 3
    assert effective_active_cap("test-resident", {"max_concurrent": 2}, env) == 2
    aligned = align_pool_config("test-resident", original, env)
    if enabled == "0":
        assert aligned is original
    else:
        assert aligned.max_slots == 3
        assert aligned.max_slots_per_principal == 3
        assert aligned.max_ephemeral_slots == 3
        assert aligned.max_total_slots == 3


def test_dynamic_backend_ceiling(tmp_path: "Path") -> None:
    import json
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import _provider_ceiling
    from core.session_plane.capabilities import DEFAULT_CAPABILITIES

    proto, cap = next(
        (proto, cap)
        for proto, cap in DEFAULT_CAPABILITIES.items()
        if cap.transport_class == "stdio_resident" and cap.backend_ids
    )
    backend_id = cap.backend_ids[0]
    config_path = Path(tmp_path) / "dynamic.json"
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path)}
    config_path.write_text(
        json.dumps({"provider_ceilings": {backend_id: 7}}), encoding="utf-8",
    )
    assert _provider_ceiling(proto, env) == 7
    assert _provider_ceiling(backend_id, env) == 7
    if backend_id != proto:
        config_path.write_text(
            json.dumps({"provider_ceilings": {proto: 3, backend_id: 7}}),
            encoding="utf-8",
        )
        assert _provider_ceiling(proto, env) == 3


@pytest.mark.parametrize("raw", [True, False, 0, -1, 1.5, "3", None])
def test_invalid_dynamic_ceiling(tmp_path: "Path", raw: object) -> None:
    import json
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import _provider_ceiling

    config_path = Path(tmp_path) / "dynamic.json"
    config_path.write_text(
        json.dumps({"provider_ceilings": {"qoder-acp": raw}}), encoding="utf-8",
    )
    assert _provider_ceiling(
        "qoder-acp", {"BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path)},
    ) == 20


@pytest.mark.parametrize("contents", ["{", "[]", "null", "{\"provider_ceilings\": []}"])
def test_invalid_dynamic_document(tmp_path: "Path", contents: str) -> None:
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import _provider_ceiling

    config_path = Path(tmp_path) / "dynamic.json"
    env = {"BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path)}
    assert _provider_ceiling("qoder-acp", env) == 20
    config_path.write_text(contents, encoding="utf-8")
    assert _provider_ceiling("qoder-acp", env) == 20


def test_single_slot_dynamic_ceiling(tmp_path: "Path") -> None:
    from pathlib import Path

    from adapters.stdio_drivers.pool_slot_alignment import align_pool_config
    from core.stdio_resident.config import StdioPoolConfig

    config_path = Path(tmp_path) / "dynamic.json"
    config_path.write_text(
        '{"provider_ceilings": {"test-resident": 1}}', encoding="utf-8",
    )
    aligned = align_pool_config(
        "test-resident",
        StdioPoolConfig(max_slots=10, max_slots_per_principal=10, max_ephemeral_slots=10),
        {
            "BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path),
            "BRIDGE_PROVIDER_CEILING_CLAMP_ENABLED": "1",
        },
    )
    assert aligned.max_slots == 1
    assert aligned.max_slots_per_principal == 1
    assert aligned.max_ephemeral_slots == 1
    assert aligned.max_total_slots == 1


def test_provider_capacity_alignment_helpers() -> None:
    from typing import cast
    from unittest.mock import Mock

    from adapters.stdio_drivers.pool_slot_alignment import (
        align_pool_slots,
        alignment_violations,
        claim_aligned_slot,
    )
    from core.stdio_resident.provider_capacity import ProviderCapacityPool

    pool_mock = Mock(spec=ProviderCapacityPool)
    pool_mock.snapshot_free_slots.return_value = {"provider-a": 2, "provider-b": 0}
    pool = cast(ProviderCapacityPool, pool_mock)
    assert align_pool_slots(pool) == {"provider-a": 2, "provider-b": 0}
    pool_mock.snapshot_free_slots.assert_called_once_with()
    assert alignment_violations(pool, {"provider-a": 2, "provider-b": 0}) == []
    assert alignment_violations(pool, {"provider-a": 1, "provider-c": 0}) == [
        "provider-a: expected 2, got 1",
        "provider-b: expected 0, got None",
        "provider-c: expected None, got 0",
    ]
    pool_mock.snapshot_free_slots.return_value = {"provider-a": 1}
    assert align_pool_slots(pool) == {"provider-a": 1}
    assert alignment_violations(pool, {"provider-a": 1}) == []
    pool_mock.claim.return_value = True
    assert claim_aligned_slot(pool, "provider-a") is True
    pool_mock.claim.assert_called_once_with("provider-a")
    pool_mock.claim.return_value = False
    assert claim_aligned_slot(pool, "provider-a") is False


@pytest.mark.parametrize("first_ephemeral", [False, True])
@pytest.mark.parametrize("overflow_ephemeral", [False, True])
def test_real_qoder_single_total_slot(tmp_path, first_ephemeral, overflow_ephemeral) -> None:
    config = alignment.align_pool_config(
        "qoder-acp", StdioPoolConfig(), {}, {"limits": {"max_concurrent": 1}},
    )
    pool = ResidentProcessPool(replace(config, lease_wait_s=0.01, cancel_grace_s=0.1))
    command = [sys.executable, "-c", "import time; time.sleep(5)"]
    key = SlotAffinityKey("owner", "chat", "qoder-acp", "step-5", "low", str(tmp_path))
    try:
        held = pool.acquire(key, lambda: command, str(tmp_path), is_ephemeral=first_ephemeral)
        assert held.is_ephemeral is first_ephemeral
        with pytest.raises(SlotLeaseTimeoutError):
            pool.acquire(replace(key, chat_key="overflow"), lambda: command, str(tmp_path), is_ephemeral=overflow_ephemeral)
        assert len(pool._slots) == 1
    finally:
        pool.shutdown()
