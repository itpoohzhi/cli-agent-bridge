"""Deterministic tests for per-turn gateway policy resolution."""

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from core.runtime_env import ConfigSnapshotError
from core.stdio_resident.config import FLAG_PERSISTENT_MCP_GATEWAY_ENABLED
from core.stdio_resident.gateway_policy import (
    GatewayPolicyInputs,
    resolve_live_flag_state,
    snapshot_effective_gateway_policy,
)

FLAG = FLAG_PERSISTENT_MCP_GATEWAY_ENABLED


@pytest.mark.parametrize(
    ("data", "env", "expected"),
    [
        ({FLAG: False}, {FLAG: "1"}, (False, "dynamic_config")),
        ({FLAG: True}, {FLAG: "0"}, (True, "dynamic_config")),
        ({}, {FLAG: "1"}, (True, "env")),
        (None, {FLAG: "0"}, (False, "env")),
        ({"unrelated": True}, {}, (None, "default")),
        (None, {}, (None, "default")),
        ({}, {FLAG: ""}, (False, "env")),
    ],
)
def test_live_source_priority(
    data: Mapping[str, object] | None,
    env: Mapping[str, str],
    expected: tuple[bool | None, str],
) -> None:
    assert resolve_live_flag_state(
        dynamic_config_reader=lambda: data, environ=env
    ) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True), (False, False), (" TRUE ", True),
        ("yes", True), ("On", True), (1, True),
        ("false", False), ("0", False), ("", False),
        (None, False), (2, False), ("enabled", False),
    ],
)
def test_dynamic_boolean_parsing(raw: object, expected: bool) -> None:
    assert resolve_live_flag_state(
        dynamic_config_reader=lambda: {FLAG: raw}, environ={}
    ) == (expected, "dynamic_config")


@pytest.mark.parametrize("raw", ["1", " TRUE ", "yes", "On", "0", "false", ""])
def test_environment_boolean_parsing(raw: str) -> None:
    expected = raw.strip().lower() in {"1", "true", "yes", "on"}
    assert resolve_live_flag_state(
        dynamic_config_reader=lambda: {}, environ={FLAG: raw}
    ) == (expected, "env")


@pytest.mark.parametrize("cfg_value", [False, True])
@pytest.mark.parametrize("live_value", [False, True])
@pytest.mark.parametrize("source", ["dynamic_config", "env"])
def test_live_source_overrides_frozen_pool(
    cfg_value: bool, live_value: bool, source: str
) -> None:
    data = {FLAG: live_value} if source == "dynamic_config" else {}
    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(cfg_value=cfg_value, cfg_is_frozen_pool=True),
        dynamic_config_reader=lambda: data,
        environ={FLAG: "1" if live_value else "0"},
    )
    assert policy.persistent_enabled is live_value
    assert policy.source == source


@pytest.mark.parametrize("source", ["dynamic_config", "env"])
def test_toggles_produce_independent_immutable_snapshots(source: str) -> None:
    data: dict[str, object] = {}
    env: dict[str, str] = {}
    snapshots = []
    for enabled in (False, True, False):
        if source == "dynamic_config":
            data[FLAG] = enabled
        else:
            env[FLAG] = "1" if enabled else "0"
        snapshots.append(snapshot_effective_gateway_policy(
            GatewayPolicyInputs(), dynamic_config_reader=lambda: data, environ=env
        ))
    assert [item.persistent_enabled for item in snapshots] == [False, True, False]
    assert [item.gateway_kind for item in snapshots] == [
        "ephemeral", "persistent", "ephemeral"
    ]
    assert all(item.source == source for item in snapshots)
    assert len({id(item) for item in snapshots}) == 3
    for item in snapshots:
        with pytest.raises((FrozenInstanceError, AttributeError)):
            setattr(item, "persistent_enabled", True)


def test_zero_canon_preserves_flag_but_disables_persistence() -> None:
    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(is_zero_canon=True),
        dynamic_config_reader=lambda: {FLAG: True}, environ={},
    )
    assert policy.persistent_enabled is True
    assert policy.source == "dynamic_config"
    assert policy.effective_persistent is False
    assert policy.gateway_kind == "ephemeral"


def test_config_error_fails_closed_over_environment_and_fallbacks() -> None:
    def broken_reader() -> Mapping[str, object] | None:
        raise ConfigSnapshotError("invalid dynamic config")

    assert resolve_live_flag_state(
        dynamic_config_reader=broken_reader, environ={FLAG: "1"}
    ) == (False, "config_error")
    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(ctx_override=True, cfg_value=True),
        dynamic_config_reader=broken_reader, environ={FLAG: "1"},
    )
    assert policy.persistent_enabled is False
    assert policy.source == "config_error"
    assert policy.gateway_kind == "ephemeral"


@pytest.mark.parametrize(
    ("context", "config", "expected", "source"),
    [
        (True, False, True, "context"),
        (False, True, False, "context"),
        (None, True, True, "config"),
        (None, False, False, "config"),
        (None, None, False, "default"),
    ],
)
def test_fallbacks_without_live_sources(
    context: bool | None, config: bool | None, expected: bool, source: str
) -> None:
    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(ctx_override=context, cfg_value=config),
        dynamic_config_reader=lambda: {}, environ={},
    )
    assert policy.persistent_enabled is expected
    assert policy.source == source
    assert policy.flag_name == FLAG
    assert policy.is_zero_canon is False
    assert policy.effective_persistent is expected


@pytest.mark.parametrize("live_value", [False, True])
@pytest.mark.parametrize("source", ["dynamic_config", "env"])
def test_live_sources_override_context(live_value: bool, source: str) -> None:
    data = {FLAG: live_value} if source == "dynamic_config" else {}
    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(ctx_override=not live_value),
        dynamic_config_reader=lambda: data,
        environ={FLAG: "1" if live_value else "0"},
    )
    assert policy.persistent_enabled is live_value
    assert policy.source == source


def test_custom_flag_and_single_reader_call_per_snapshot() -> None:
    calls = 0

    def reader() -> Mapping[str, object]:
        nonlocal calls
        calls += 1
        return {"CUSTOM_GATEWAY": True, FLAG: False}

    policy = snapshot_effective_gateway_policy(
        GatewayPolicyInputs(flag_name="CUSTOM_GATEWAY"),
        dynamic_config_reader=reader, environ={"CUSTOM_GATEWAY": "0"},
    )
    assert calls == 1
    assert policy.flag_name == "CUSTOM_GATEWAY"
    assert policy.persistent_enabled is True
    assert policy.source == "dynamic_config"


def test_default_reader_uses_explicit_temporary_path(tmp_path: Path) -> None:
    config_path = tmp_path / "dynamic_config.json"
    config_path.write_text('{"' + FLAG + '": false}', encoding="utf-8")
    assert resolve_live_flag_state(environ={
        "BRIDGE_DYNAMIC_CONFIG_PATH": str(config_path), FLAG: "1"
    }) == (False, "dynamic_config")


def test_inputs_are_immutable() -> None:
    inputs = GatewayPolicyInputs()
    with pytest.raises((FrozenInstanceError, AttributeError)):
        setattr(inputs, "ctx_override", True)
