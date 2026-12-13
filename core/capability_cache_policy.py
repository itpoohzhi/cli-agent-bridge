'''Pure, zero-I/O capability cache transition policies.'''

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

_MAX_CACHE_ENTRIES = 256


@dataclass(frozen=True)
class CatalogScope:
    binary_sha256: str
    account_scope: str
    model_id: str
    effort: str


class CapabilityState(str, Enum):
    UNKNOWN = 'unknown'
    SOFT_SUSPECT = 'soft_suspect'
    CONFIRMED_MISSING = 'confirmed_missing'
    VALID = 'valid'


class CapabilityEvent(str, Enum):
    ORIGIN_ERROR = 'origin_error'
    CLIENT_400_UNSUPPORTED = 'client_400_unsupported'
    CATALOG_OK = 'catalog_ok'
    TTL_EXPIRED = 'ttl_expired'


@dataclass(frozen=True)
class CapabilityCacheConfig:
    enabled: bool = False
    soft_ttl_s: float = 30.0
    confirmed_ttl_s: float = 300.0
    reject_threshold: int = 2
    max_entries: int = 256
    stale_grace_s: float = 15.0


@dataclass(frozen=True)
class CapabilityEntry:
    state: CapabilityState
    reject_count: int
    updated_at: float
    expires_at: float


@dataclass(frozen=True)
class CapabilityDecision:
    next_entry: CapabilityEntry
    allow_effort: bool
    degraded_reason: str


def _entry_ttl_s(
    state: CapabilityState, config: CapabilityCacheConfig
) -> float:
    if state in (CapabilityState.CONFIRMED_MISSING, CapabilityState.VALID):
        return config.confirmed_ttl_s
    return config.soft_ttl_s


def _normalize_entry(
    entry: CapabilityEntry | None,
    now: float,
    config: CapabilityCacheConfig,
) -> CapabilityEntry:
    if entry is None or now >= entry.expires_at:
        return CapabilityEntry(
            CapabilityState.UNKNOWN,
            0,
            now,
            now + config.soft_ttl_s,
        )
    return entry


def _origin_error(
    entry: CapabilityEntry,
) -> tuple[CapabilityState, int, str]:
    if entry.state is CapabilityState.SOFT_SUSPECT:
        return CapabilityState.UNKNOWN, 0, 'origin_error'
    if entry.state is CapabilityState.CONFIRMED_MISSING:
        return CapabilityState.CONFIRMED_MISSING, 0, 'confirmed_missing'
    return entry.state, 0, 'origin_error'


def _unsupported(
    entry: CapabilityEntry, config: CapabilityCacheConfig
) -> tuple[CapabilityState, int, str]:
    reject_count = entry.reject_count + 1
    if (
        entry.state is CapabilityState.CONFIRMED_MISSING
        or reject_count >= config.reject_threshold
    ):
        return (
            CapabilityState.CONFIRMED_MISSING,
            reject_count,
            'confirmed_missing',
        )
    return CapabilityState.SOFT_SUSPECT, reject_count, 'soft_suspect'


def _apply_event(
    entry: CapabilityEntry,
    event: CapabilityEvent,
    config: CapabilityCacheConfig,
) -> tuple[CapabilityState, int, str]:
    if event is CapabilityEvent.ORIGIN_ERROR:
        return _origin_error(entry)
    if event is CapabilityEvent.CLIENT_400_UNSUPPORTED:
        return _unsupported(entry, config)
    if event is CapabilityEvent.CATALOG_OK:
        return CapabilityState.VALID, 0, ''
    return CapabilityState.UNKNOWN, 0, 'expired'


def evaluate_capability_transition(
    entry: CapabilityEntry | None,
    event: CapabilityEvent,
    now: float,
    config: CapabilityCacheConfig,
) -> CapabilityDecision:
    '''Evaluate one observation against the complete transition table.'''
    if not config.enabled:
        unchanged = entry or CapabilityEntry(
            CapabilityState.UNKNOWN, 0, now, now
        )
        return CapabilityDecision(unchanged, True, 'capability_cache_disabled')

    base = _normalize_entry(entry, now, config)
    if event is CapabilityEvent.TTL_EXPIRED:
        base = CapabilityEntry(
            CapabilityState.UNKNOWN,
            0,
            now,
            now + config.soft_ttl_s,
        )
    next_state, reject_count, reason = _apply_event(base, event, config)
    next_entry = CapabilityEntry(
        next_state,
        reject_count,
        now,
        now + _entry_ttl_s(next_state, config),
    )
    return CapabilityDecision(
        next_entry,
        next_state is not CapabilityState.CONFIRMED_MISSING,
        reason,
    )


def is_catalog_observation_stale(
    observed_at: float,
    now: float,
    ttl_s: float,
    stale_grace_s: float,
) -> tuple[bool, bool]:
    '''Return expiry and the half-open stale-while-revalidate window.'''
    expires_at = observed_at + ttl_s
    is_expired = now >= expires_at
    within_stale_grace = is_expired and now < expires_at + stale_grace_s
    return is_expired, within_stale_grace


def evict_lru_keys(
    keys_in_order: tuple[CatalogScope, ...], max_entries: int
) -> tuple[CatalogScope, ...]:
    '''Return oldest keys to evict; input order is LRU to MRU.'''
    limit = min(max(max_entries, 0), _MAX_CACHE_ENTRIES)
    overflow = max(len(keys_in_order) - limit, 0)
    return keys_in_order[:overflow]
