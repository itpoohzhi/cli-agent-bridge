"""Standby lease state machine: single owner of standby slot leases.

Leases are keyed by ``(pool_generation, slot_id, claim_seq)``. A claimed slot is
freed exactly once, on terminal slot finish; stale or duplicate releases are
safe no-ops.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Final, Literal

LeaseState = Literal["idle", "claimed", "bound", "released", "quarantined"]

_ACTIVE_STATES: Final[tuple[LeaseState, ...]] = ("claimed", "bound")
_REASON_TTL_EXPIRED: Final[str] = "ttl_expired"


@dataclass(frozen=True, slots=True)
class LeaseKey:
    """Unique identity of one claim on one slot in one pool generation."""

    pool_generation: int
    slot_id: str
    claim_seq: int


@dataclass(frozen=True, slots=True)
class LeaseRecord:
    """Immutable snapshot of a lease."""

    key: LeaseKey
    state: LeaseState
    session_key: str
    created_mono: float
    expires_mono: float
    release_reason: str = ""


class StandbyLeaseRegistry:
    """Thread-safe registry owning every standby lease transition.

    Only ``claim``, ``bind``, ``release`` and ``reap_expired`` mutate state.
    """

    def __init__(
        self,
        *,
        default_ttl_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._default_ttl_s: float = default_ttl_s
        self._clock: Callable[[], float] = clock
        self._lock: threading.Lock = threading.Lock()
        self._leases: dict[LeaseKey, LeaseRecord] = {}
        self._claim_seq: int = 0

    def claim(
        self,
        pool_generation: int,
        slot_id: str,
        session_key: str,
        *,
        ttl_s: float | None = None,
    ) -> LeaseRecord:
        """Create a new ``claimed`` lease under a fresh claim sequence."""
        effective_ttl = self._default_ttl_s if ttl_s is None else ttl_s
        with self._lock:
            now = self._clock()
            self._claim_seq += 1
            key = LeaseKey(pool_generation, slot_id, self._claim_seq)
            record = LeaseRecord(
                key=key,
                state="claimed",
                session_key=session_key,
                created_mono=now,
                expires_mono=now + effective_ttl,
            )
            self._leases[key] = record
            return record

    def bind(self, key: LeaseKey, session_key: str) -> bool:
        """Move ``claimed`` to ``bound`` for the matching, unexpired session."""
        with self._lock:
            record = self._leases.get(key)
            if record is None or record.state != "claimed":
                return False
            if record.session_key != session_key:
                return False
            if self._clock() >= record.expires_mono:
                return False
            self._leases[key] = replace(record, state="bound")
            return True

    def release(
        self,
        key: LeaseKey,
        *,
        reason: str = "slot_finish",
        quarantine: bool = False,
    ) -> bool:
        """Terminate an active lease once; stale or unknown keys are no-ops."""
        terminal: LeaseState = "quarantined" if quarantine else "released"
        with self._lock:
            record = self._leases.get(key)
            if record is None or record.state not in _ACTIVE_STATES:
                return False
            self._leases[key] = replace(
                record, state=terminal, release_reason=reason
            )
            return True

    def reap_expired(
        self, *, now_mono: float | None = None
    ) -> tuple[LeaseKey, ...]:
        """Quarantine every active lease whose TTL has elapsed."""
        with self._lock:
            now = self._clock() if now_mono is None else now_mono
            expired = tuple(
                record
                for record in self._leases.values()
                if record.state in _ACTIVE_STATES and now >= record.expires_mono
            )
            for record in expired:
                self._leases[record.key] = replace(
                    record,
                    state="quarantined",
                    release_reason=_REASON_TTL_EXPIRED,
                )
            return tuple(record.key for record in expired)

    def active_leases(self) -> tuple[LeaseRecord, ...]:
        """Return snapshots of all claimed or bound leases."""
        with self._lock:
            return tuple(
                record
                for record in self._leases.values()
                if record.state in _ACTIVE_STATES
            )

    def get(self, key: LeaseKey) -> LeaseRecord | None:
        """Return the lease for ``key``, including terminal ones."""
        with self._lock:
            return self._leases.get(key)

    def active_count(self) -> int:
        """Return the number of claimed or bound leases."""
        return len(self.active_leases())
