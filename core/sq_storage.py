"""Coordinated mirror+checkpoint binding so SQ storage never splits in two.

``SlidingQuarantineRuntime.bind_storage`` is the single entry point that
swaps the mirror and its checkpoint store together, so a caller can never
observe a runtime whose mirror points at production state while its
checkpoint (and therefore ``effects``) still points at the constructor's
default path, or vice versa.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import HealthCheckpointStore
from core.sq_types import ConfigSnapshot


@dataclass(frozen=True, slots=True)
class StorageBinding:
    """Resolved mirror + checkpoint pairing for one runtime storage swap."""

    mirror: LockedCacheMirror
    checkpoint_path: Path
    checkpoint: HealthCheckpointStore


def resolve_checkpoint_path(
    mirror_path: str | Path | None,
    *,
    explicit_checkpoint_path: str | Path | None,
    env: dict[str, str] | None = None,
) -> Path | None:
    """Explicit constructor path wins, then env override, then mirror-derived path."""
    if explicit_checkpoint_path is not None:
        return Path(explicit_checkpoint_path)
    env_value = (os.environ if env is None else env).get("BRIDGE_SQ_CHECKPOINT_PATH")
    if env_value:
        return Path(env_value)
    if mirror_path is None:
        return None
    return Path(f"{mirror_path}.sq-checkpoint")


def build_storage_binding(
    mirror: LockedCacheMirror,
    *,
    mirror_path: str | Path | None,
    explicit_checkpoint_path: str | Path | None,
    fallback_checkpoint_path: Path,
    config: ConfigSnapshot,
) -> StorageBinding:
    """Bind one mirror to its checkpoint store, tolerating pathless mock mirrors."""
    resolved_mirror_path = mirror_path
    if resolved_mirror_path is None:
        resolved_mirror_path = getattr(mirror, "cache_path", None)
    checkpoint_path = resolve_checkpoint_path(
        resolved_mirror_path, explicit_checkpoint_path=explicit_checkpoint_path,
    )
    if checkpoint_path is None:
        checkpoint_path = fallback_checkpoint_path
    checkpoint = HealthCheckpointStore(checkpoint_path, config=config)
    return StorageBinding(mirror, checkpoint_path, checkpoint)
