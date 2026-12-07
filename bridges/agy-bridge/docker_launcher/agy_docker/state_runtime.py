"""Translate shared runtime state plans into Docker mount requests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from runtime_state.contracts import (
    RuntimeStateIdentity,
    RuntimeStateLayout,
    RuntimeStatePlan,
)
from runtime_state.layout import build_runtime_state_layout
from runtime_state.filesystem import RuntimeStateLease, acquire_runtime_state_lease

from .contracts import DockerConfig, MountSpec
from .state_profile import AGY_CLI_STATE_PROFILE, verify_state_profile


@dataclass(frozen=True)
class DockerRuntimeStatePlan:
    """Docker mounts and identities derived from the shared state layout."""

    layout: RuntimeStateLayout
    mount_specs: tuple[MountSpec, ...]
    storage_scope_key: str
    process_identity: str


def assemble_runtime_state_plan(
    layout: RuntimeStateLayout, *, config_digest: str = ""
) -> DockerRuntimeStatePlan:
    """Translate state mounts without introducing another paths table."""
    mounts = tuple(
        MountSpec(source=spec.source, destination=spec.target, writable=spec.writable)
        for spec in layout.mount_specs
    )
    process_identity = (
        f"{config_digest}:{layout.layout_digest}"
        if config_digest
        else layout.layout_digest
    )
    return DockerRuntimeStatePlan(
        layout=layout,
        mount_specs=mounts,
        storage_scope_key=layout.storage_scope_key,
        process_identity=process_identity,
    )


def build_slot_runtime_state_plan(
    cfg: DockerConfig, slot: str, generation: str
) -> RuntimeStatePlan | None:
    """Build the shared state plan for an enabled slot."""
    if not cfg.runtime_state.enabled:
        return None
    verify_state_profile(AGY_CLI_STATE_PROFILE)
    # Older RuntimeStateConfig contracts do not expose a config digest.
    config_digest: object = getattr(cfg.runtime_state, "config_digest", "")
    if not isinstance(config_digest, str):
        raise ValueError("Runtime state config_digest must be a string")
    identity = RuntimeStateIdentity(
        slot_name=slot,
        generation=generation,
        config_digest=config_digest,
    )
    layout = build_runtime_state_layout(
        cfg.runtime_state, identity, Path(cfg.container_home), AGY_CLI_STATE_PROFILE
    )
    return RuntimeStatePlan(
        config=cfg.runtime_state,
        identity=identity,
        profile=AGY_CLI_STATE_PROFILE,
        layout=layout,
    )


def acquire_verified_state_lease(
    plan: RuntimeStatePlan | None, *, blocking: bool = True
) -> RuntimeStateLease | None:
    """Acquire the shared runtime state lease when state is enabled."""
    if not isinstance(plan, RuntimeStatePlan) or not plan.config.enabled:
        return None
    return acquire_runtime_state_lease(plan.layout, blocking=blocking)
