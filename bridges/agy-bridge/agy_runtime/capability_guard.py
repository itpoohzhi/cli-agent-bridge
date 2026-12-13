"""Thread-safe, scoped adapter for the pure capability cache policy."""

from __future__ import annotations

import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import replace

from core.capability_cache_policy import (
    CapabilityCacheConfig,
    CapabilityDecision,
    CapabilityEntry,
    CapabilityEvent,
    CapabilityState,
    CatalogScope,
    evaluate_capability_transition,
    evict_lru_keys,
)


def capability_policy_v2_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Read the restartless switch; disabled unless explicitly enabled."""
    env = os.environ if environ is None else environ
    return env.get("AGY_CAPABILITY_POLICY_V2", "0").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _number(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        value = float(env.get("AGY_CAPABILITY_" + name, str(default)))
    except (TypeError, ValueError, OverflowError):
        return default
    return value if math.isfinite(value) and value >= 0 else default


def capability_config_from_env(
    environ: Mapping[str, str] | None = None,
) -> CapabilityCacheConfig:
    """Read policy settings, preserving defaults for invalid values."""
    env = os.environ if environ is None else environ
    defaults = CapabilityCacheConfig()
    return CapabilityCacheConfig(
        enabled=capability_policy_v2_enabled(env),
        soft_ttl_s=_number(env, "SOFT_TTL_S", defaults.soft_ttl_s),
        confirmed_ttl_s=_number(env, "CONFIRMED_TTL_S", defaults.confirmed_ttl_s),
        reject_threshold=max(2, int(_number(env, "REJECT_THRESHOLD", defaults.reject_threshold))),
        max_entries=min(256, int(_number(env, "MAX_ENTRIES", defaults.max_entries))),
        stale_grace_s=_number(env, "STALE_GRACE_S", defaults.stale_grace_s),
    )


class CapabilityGuard:
    """Bounded LRU; the default instance rereads configuration on every call."""

    def __init__(
        self,
        config: CapabilityCacheConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[CatalogScope, CapabilityEntry] = OrderedDict()

    def _settings(self) -> CapabilityCacheConfig:
        config = self._config if self._config is not None else capability_config_from_env()
        return replace(
            config,
            reject_threshold=max(2, config.reject_threshold),
            max_entries=min(256, max(0, config.max_entries)),
        )

    def _now(self, now: float | None) -> float:
        if now is not None:
            return now
        return time.monotonic() if self._clock is None else self._clock()

    def _trim(self, config: CapabilityCacheConfig) -> None:
        for key in evict_lru_keys(tuple(self._entries), config.max_entries):
            del self._entries[key]

    def record_event(
        self,
        scope: CatalogScope,
        event: CapabilityEvent,
        now: float | None = None,
    ) -> CapabilityDecision:
        config = self._settings()
        with self._lock:
            timestamp = self._now(now)
            if not config.enabled:
                return evaluate_capability_transition(None, event, timestamp, config)
            self._trim(config)
            decision = evaluate_capability_transition(
                self._entries.get(scope), event, timestamp, config,
            )
            self._entries[scope] = decision.next_entry
            self._entries.move_to_end(scope)
            self._trim(config)
            return decision

    def is_effort_confirmed_missing(
        self, scope: CatalogScope, now: float | None = None,
    ) -> bool:
        config = self._settings()
        if not config.enabled:
            return False
        with self._lock:
            self._trim(config)
            entry = self._entries.get(scope)
            if entry is None:
                return False
            if self._now(now) >= entry.expires_at:
                del self._entries[scope]
                return False
            self._entries.move_to_end(scope)
            return entry.state is CapabilityState.CONFIRMED_MISSING

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        with self._lock:
            self._trim(self._settings())
            return len(self._entries)


_DEFAULT_GUARD = CapabilityGuard()


def _scope(model: str, effort: str, binary_sha: str, account: str) -> CatalogScope:
    return CatalogScope(
        binary_sha,
        account,
        str(model or "").strip(),
        str(effort or "").strip().lower(),
    )


def record_scoped_effort_event(
    model: str,
    effort: str,
    scope_binary_sha: str = "default",
    scope_account: str = "default",
    is_origin_error: bool = False,
) -> CapabilityDecision:
    event = (
        CapabilityEvent.ORIGIN_ERROR
        if is_origin_error else CapabilityEvent.CLIENT_400_UNSUPPORTED
    )
    return _DEFAULT_GUARD.record_event(
        _scope(model, effort, scope_binary_sha, scope_account), event,
    )


def is_scoped_effort_rejected(
    model: str,
    effort: str,
    scope_binary_sha: str = "default",
    scope_account: str = "default",
) -> bool:
    return _DEFAULT_GUARD.is_effort_confirmed_missing(
        _scope(model, effort, scope_binary_sha, scope_account),
    )


def reset_capability_guard() -> None:
    _DEFAULT_GUARD.clear()
