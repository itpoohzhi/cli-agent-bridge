from __future__ import annotations

from pathlib import Path

from .contracts import (
    RuntimeStateConfig,
    RuntimeStateIdentity,
    RuntimeStateLayout,
    RuntimeStateProfile,
    StateMountSpec,
    _digest_parts,
    _sanitize_state_segment,
)

DEFAULT_LEAVES: tuple[str, ...] = ("conversations", "brain", "implicit")
DEFAULT_TARGET_SUBDIR = Path(".gemini/antigravity-cli")


def sanitize_state_segment(raw: str, max_len: int = 64) -> str:
    """Return a bounded path segment with a stable hash of the original value."""
    return _sanitize_state_segment(raw, max_len)


def build_runtime_state_layout(
    config: RuntimeStateConfig,
    identity: RuntimeStateIdentity,
    container_home: Path,
    profile: RuntimeStateProfile | None = None,
) -> RuntimeStateLayout:
    """Project state paths and identity without performing filesystem operations."""
    if not config.enabled:
        return RuntimeStateLayout(
            identity, config.root, container_home, (), (), "", ""
        )
    selected = profile if profile is not None else RuntimeStateProfile()
    host_base = config.root / "v1" / identity.safe_slot / identity.safe_generation
    mounts = tuple(
        StateMountSpec(
            source=host_base / leaf,
            target=container_home / selected.target_subdir / leaf,
            writable=True,
        )
        for leaf in selected.leaves
    )
    scope_key = _digest_parts(
        (
            "v1", identity.namespace, config.root.as_posix(), selected.name,
            selected.target_subdir, *selected.leaves,
        )
    )
    layout_digest = _digest_parts(
        (
            scope_key, identity.config_digest, container_home.as_posix(),
            config.mode, str(config.snapshot_rw),
            *(spec.target.as_posix() for spec in mounts),
        )
    )
    return RuntimeStateLayout(
        identity, config.root, container_home, mounts,
        tuple((leaf, host_base / leaf) for leaf in selected.leaves),
        scope_key, layout_digest,
    )
