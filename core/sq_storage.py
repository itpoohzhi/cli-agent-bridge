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

from core.sq_bundle_store import HealthBundleStore
from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import HealthCheckpointStore
from core.sq_types import ConfigSnapshot

BUNDLE_SUFFIX = ".v2.json"


@dataclass(frozen=True, slots=True)
class StorageBinding:
    """Resolved mirror + checkpoint pairing for one runtime storage swap."""

    mirror: LockedCacheMirror
    checkpoint_path: Path
    checkpoint: HealthCheckpointStore
    bundle_store: HealthBundleStore | None = None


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


def resolve_bundle_path(checkpoint_path: Path) -> Path:
    """Keep a bundle path as is, otherwise name the bundle beside its checkpoint."""
    if checkpoint_path.name.endswith(BUNDLE_SUFFIX):
        return checkpoint_path
    return checkpoint_path.with_name(f"{checkpoint_path.name.removesuffix('.json')}{BUNDLE_SUFFIX}")


def _flock_timeout_s(config: ConfigSnapshot, env: dict[str, str] | None = None) -> float:
    """Env override wins over the policy snapshot; a malformed value is an error."""
    raw = (os.environ if env is None else env).get("BRIDGE_SQ_FLOCK_TIMEOUT_S", "").strip()
    return float(raw) if raw else config.file_lock_timeout_s


def build_storage_binding(
    mirror: LockedCacheMirror,
    *,
    mirror_path: str | Path | None,
    explicit_checkpoint_path: str | Path | None,
    fallback_checkpoint_path: Path,
    config: ConfigSnapshot,
    use_bundle: bool = False,
) -> StorageBinding:
    """Bind one mirror to its checkpoint store, tolerating pathless mock mirrors.

    A bundle store is attached for a ``.v2.json`` checkpoint path or on request.
    """
    resolved_mirror_path = mirror_path
    if resolved_mirror_path is None:
        resolved_mirror_path = getattr(mirror, "cache_path", None)
    checkpoint_path = resolve_checkpoint_path(
        resolved_mirror_path, explicit_checkpoint_path=explicit_checkpoint_path,
    )
    if checkpoint_path is None:
        checkpoint_path = fallback_checkpoint_path
    checkpoint = HealthCheckpointStore(checkpoint_path, config=config)
    bundle_path = resolve_bundle_path(checkpoint_path)
    bundle_store = None
    if use_bundle or bundle_path == checkpoint_path:
        bundle_store = HealthBundleStore(
            bundle_path, config=config, file_lock_timeout_s=_flock_timeout_s(config),
        )
    return StorageBinding(mirror, checkpoint_path, checkpoint, bundle_store)
