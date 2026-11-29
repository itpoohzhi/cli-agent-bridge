from __future__ import annotations

from collections.abc import Mapping
import logging
import threading

from core.stream_resilience_runtime import read_passthrough_timeout_overrides


class PassthroughOverrideWarningOwner:
    """Thread-safe owner that deduplicates passthrough override and corrupt snapshot warnings."""

    def __init__(self) -> None:
        self._warned: set[tuple[str, str]] = set()
        self._corrupt_warned: bool = False
        self._lock = threading.Lock()

    def should_warn_override(self, env_key: str, raw_val: str) -> bool:
        """Return True only the first time a (env_key, raw_val) override is seen."""
        key = (env_key, raw_val)
        with self._lock:
            if key in self._warned:
                return False
            self._warned.add(key)
            return True

    def should_warn_corrupt(self) -> bool:
        """Return True only the first time a corrupt snapshot is seen since last healthy read."""
        with self._lock:
            if self._corrupt_warned:
                return False
            self._corrupt_warned = True
            return True

    def mark_healthy(self) -> None:
        """Reset corrupt-snapshot warning state after a non-corrupt snapshot read."""
        with self._lock:
            self._corrupt_warned = False

    def warned_snapshot(self) -> frozenset[tuple[str, str]]:
        """Return a read-only snapshot of warned (env_key, raw_val) pairs."""
        with self._lock:
            return frozenset(self._warned)

    def reset(self) -> None:
        """Clear all deduplication state for deterministic tests."""
        with self._lock:
            self._warned.clear()
            self._corrupt_warned = False


_DEFAULT_OWNER = PassthroughOverrideWarningOwner()


def get_default_override_warning_owner() -> PassthroughOverrideWarningOwner:
    """Return the process-scoped default PassthroughOverrideWarningOwner."""
    return _DEFAULT_OWNER


def apply_passthrough_timeout_overrides(
    env: Mapping[str, str],
    log: logging.Logger,
    owner: PassthroughOverrideWarningOwner | None = None,
) -> dict[str, str]:
    """Apply passthrough timeout overrides onto a copy of env with deduplicated warnings."""
    active_owner = _DEFAULT_OWNER if owner is None else owner
    overrides, broken = read_passthrough_timeout_overrides(env)
    if broken:
        if active_owner.should_warn_corrupt():
            log.warning(
                "passthrough_dynamic_config_corrupt: ignoring snapshot, falling back to env/defaults"
            )
    else:
        active_owner.mark_healthy()
    pt_env: dict[str, str] = dict(env)
    # Приоритет совпадает со StreamResilienceConfig и DynamicFlagSource: dynamic_config.json > env > ladder > default.
    for env_key, raw_val in overrides.items():
        if env.get(env_key) and active_owner.should_warn_override(env_key, raw_val):
            log.warning("passthrough_dynamic_config_overrides_env: key=%s", env_key)
        pt_env[env_key] = raw_val
    return pt_env
