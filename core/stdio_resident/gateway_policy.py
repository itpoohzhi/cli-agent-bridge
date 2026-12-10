"""Resolve live gateway flags into immutable per-turn policy snapshots."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from core.runtime_env import ConfigSnapshotError, read_config_snapshot
from core.stdio_resident.config import FLAG_PERSISTENT_MCP_GATEWAY_ENABLED

PolicySource = Literal[
    "dynamic_config", "env", "context", "config", "default", "config_error"
]


@dataclass(frozen=True, slots=True)
class EffectiveGatewayPolicy:
    persistent_enabled: bool
    source: PolicySource
    flag_name: str = FLAG_PERSISTENT_MCP_GATEWAY_ENABLED
    is_zero_canon: bool = False

    @property
    def effective_persistent(self) -> bool:
        return self.persistent_enabled and not self.is_zero_canon

    @property
    def gateway_kind(self) -> Literal["persistent", "ephemeral"]:
        return "persistent" if self.effective_persistent else "ephemeral"


@dataclass(frozen=True, slots=True)
class GatewayPolicyInputs:
    is_zero_canon: bool = False
    ctx_override: bool | None = None
    cfg_value: bool | None = None
    cfg_is_frozen_pool: bool = False
    flag_name: str = FLAG_PERSISTENT_MCP_GATEWAY_ENABLED


def _parse_bool(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def resolve_live_flag_state(
    flag_name: str = FLAG_PERSISTENT_MCP_GATEWAY_ENABLED,
    *,
    dynamic_config_reader: Callable[[], Mapping[str, object] | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool | None, PolicySource]:
    env = os.environ if environ is None else environ
    try:
        if dynamic_config_reader is not None:
            data = dynamic_config_reader()
        else:
            path = env.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser(
                "~/.config/cli-agent-bridge/dynamic_config.json"
            )
            data = read_config_snapshot(path)
    except ConfigSnapshotError:
        return False, "config_error"
    if data is not None and flag_name in data:
        return _parse_bool(data[flag_name]), "dynamic_config"
    if flag_name in env:
        return _parse_bool(env[flag_name]), "env"
    return None, "default"


def snapshot_effective_gateway_policy(
    inputs: GatewayPolicyInputs,
    *,
    dynamic_config_reader: Callable[[], Mapping[str, object] | None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> EffectiveGatewayPolicy:
    live_val, source = resolve_live_flag_state(
        inputs.flag_name,
        dynamic_config_reader=dynamic_config_reader,
        environ=environ,
    )
    if live_val is not None:
        enabled = live_val
    elif inputs.ctx_override is not None:
        enabled, source = bool(inputs.ctx_override), "context"
    elif inputs.cfg_value is not None:
        enabled, source = bool(inputs.cfg_value), "config"
    else:
        enabled, source = False, "default"
    return EffectiveGatewayPolicy(
        persistent_enabled=enabled,
        source=source,
        flag_name=inputs.flag_name,
        is_zero_canon=inputs.is_zero_canon,
    )
