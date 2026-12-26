"""Configuration, kill-switch flag, monotonic backoff, and reason codes for SQ recovery.

Pure policy module (no filesystem or lock I/O): provides env-driven recovery
settings, deterministic exponential backoff scheduling, and bounded non-sensitive
reason labels for telemetry.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS
from core.sq_bundle_receipt import RecoveryResult

RECOVERY_FLAG_ENV: Final[str] = "BRIDGE_SQ_BUNDLE_RECOVERY_ENABLED"
RECOVERY_CHUNK_BYTES_ENV: Final[str] = "BRIDGE_SQ_BUNDLE_RECOVERY_CHUNK_BYTES"
RECOVERY_BASE_INTERVAL_ENV: Final[str] = "BRIDGE_SQ_BUNDLE_RECOVERY_BASE_INTERVAL_S"
RECOVERY_MAX_BACKOFF_ENV: Final[str] = "BRIDGE_SQ_BUNDLE_RECOVERY_MAX_BACKOFF_S"

RECOVERY_DEFAULT_CHUNK_BYTES: Final[int] = 65536
RECOVERY_DEFAULT_MAX_BACKOFF_S: Final[float] = 60.0

_WORKER_INTERVAL_ENV_KEY: Final[str] = "BRIDGE_SQ_WORKER_INTERVAL_S"
_TRUTHY_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_EXTRA_REASON_CODES: Final[frozenset[str]] = frozenset({
    "disabled",
    "no_receipt",
    "generic_unknown",
})

RECOVERY_REASON_CODES: Final[frozenset[str]] = (
    frozenset(member.name.lower() for member in RecoveryResult) | _EXTRA_REASON_CODES
)

__all__ = [
    "RECOVERY_BASE_INTERVAL_ENV",
    "RECOVERY_CHUNK_BYTES_ENV",
    "RECOVERY_DEFAULT_CHUNK_BYTES",
    "RECOVERY_DEFAULT_MAX_BACKOFF_S",
    "RECOVERY_FLAG_ENV",
    "RECOVERY_MAX_BACKOFF_ENV",
    "RECOVERY_REASON_CODES",
    "RecoveryBackoffState",
    "RecoveryConfig",
    "initial_retry_deadline",
    "is_retry_due",
    "load_recovery_config",
    "next_retry_state",
    "recovery_reason_code",
]


def _is_positive_finite(value: float) -> bool:
    return math.isfinite(value) and value > 0.0


def _default_base_interval_s() -> float:
    return float(SQ_THRESHOLD_ENV_DEFAULTS[_WORKER_INTERVAL_ENV_KEY])


def _parse_bool_flag(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in _TRUTHY_VALUES


def _parse_positive_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        parsed = int(stripped)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _parse_positive_float(raw: str | None, default: float) -> float:
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        parsed = float(stripped)
    except ValueError:
        return default
    return parsed if _is_positive_finite(parsed) else default


@dataclass(frozen=True, slots=True)
class RecoveryConfig:
    """Immutable runtime policy for bounded SQ unknown-commit auto-recovery."""

    enabled: bool
    chunk_bytes: int
    base_interval_s: float
    max_backoff_s: float

    def __post_init__(self) -> None:
        if isinstance(self.chunk_bytes, bool) or self.chunk_bytes <= 0:
            raise ValueError("chunk_bytes must be a positive int")
        if not _is_positive_finite(self.base_interval_s):
            raise ValueError("base_interval_s must be finite and > 0")
        if not _is_positive_finite(self.max_backoff_s):
            raise ValueError("max_backoff_s must be finite and > 0")
        if self.max_backoff_s < self.base_interval_s:
            raise ValueError("max_backoff_s must be >= base_interval_s")


def load_recovery_config(
    env: Mapping[str, str] | None = None,
    *,
    default_base_interval_s: float | None = None,
) -> RecoveryConfig:
    """Load RecoveryConfig from env mapping (or os.environ) with safe defaults."""
    source: Mapping[str, str] = os.environ if env is None else env
    fallback_base = (
        default_base_interval_s
        if default_base_interval_s is not None and _is_positive_finite(default_base_interval_s)
        else _default_base_interval_s()
    )
    enabled = _parse_bool_flag(source.get(RECOVERY_FLAG_ENV))
    chunk_bytes = _parse_positive_int(
        source.get(RECOVERY_CHUNK_BYTES_ENV),
        RECOVERY_DEFAULT_CHUNK_BYTES,
    )
    base_interval_s = _parse_positive_float(
        source.get(RECOVERY_BASE_INTERVAL_ENV),
        fallback_base,
    )
    raw_max_backoff = _parse_positive_float(
        source.get(RECOVERY_MAX_BACKOFF_ENV),
        RECOVERY_DEFAULT_MAX_BACKOFF_S,
    )
    max_backoff_s = max(raw_max_backoff, base_interval_s)
    return RecoveryConfig(
        enabled=enabled,
        chunk_bytes=chunk_bytes,
        base_interval_s=base_interval_s,
        max_backoff_s=max_backoff_s,
    )


@dataclass(frozen=True, slots=True)
class RecoveryBackoffState:
    """Pure monotonic backoff state for one unknown-commit recovery sequence."""

    failure_count: int
    next_retry_at_s: float | None

    def __post_init__(self) -> None:
        if isinstance(self.failure_count, bool) or self.failure_count < 0:
            raise ValueError("failure_count must be an int >= 0")
        if self.next_retry_at_s is not None and not math.isfinite(self.next_retry_at_s):
            raise ValueError("next_retry_at_s must be finite or None")


def initial_retry_deadline(now_s: float, config: RecoveryConfig) -> RecoveryBackoffState:
    """Schedule the first recovery attempt at now_s + config.base_interval_s."""
    if not math.isfinite(now_s):
        raise ValueError("now_s must be finite")
    delay = min(config.base_interval_s, config.max_backoff_s)
    return RecoveryBackoffState(failure_count=0, next_retry_at_s=now_s + delay)


def next_retry_state(
    state: RecoveryBackoffState,
    now_s: float,
    config: RecoveryConfig,
    *,
    jitter_s: float = 0.0,
) -> RecoveryBackoffState:
    """Advance backoff after a failed recovery attempt with bounded non-negative jitter."""
    if not math.isfinite(now_s):
        raise ValueError("now_s must be finite")
    if not math.isfinite(jitter_s) or jitter_s < 0.0:
        raise ValueError("jitter_s must be finite and >= 0")
    next_failures = state.failure_count + 1
    try:
        scaled = math.ldexp(config.base_interval_s, next_failures)
    except OverflowError:
        base_delay = config.max_backoff_s
    else:
        base_delay = min(scaled, config.max_backoff_s)
    delay = min(base_delay + jitter_s, config.max_backoff_s)
    return RecoveryBackoffState(
        failure_count=next_failures,
        next_retry_at_s=now_s + delay,
    )


def is_retry_due(state: RecoveryBackoffState, now_s: float) -> bool:
    """Return True iff a retry is scheduled and now_s has reached its deadline."""
    if not math.isfinite(now_s):
        raise ValueError("now_s must be finite")
    return state.next_retry_at_s is not None and now_s >= state.next_retry_at_s


def recovery_reason_code(result: RecoveryResult | str | None) -> str:
    """Map a recovery outcome or label to a bounded, non-sensitive reason code."""
    if isinstance(result, RecoveryResult):
        return result.name.lower()
    if isinstance(result, str):
        normalized = result.strip().lower()
        if normalized in RECOVERY_REASON_CODES:
            return normalized
    return "generic_unknown"
