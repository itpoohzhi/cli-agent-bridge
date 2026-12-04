"""Thread-safe standby failure/fallback counters and bounded recent diagnostics store."""
from __future__ import annotations

from collections import deque
from enum import Enum
import threading
from typing import Mapping

_DEFAULT_MAX_DIAGNOSTICS = 64
_FORBIDDEN_KEYS = ("raw_tail", "raw_stderr", "prompt", "stdin_payload")


class StandbyEventKind(str, Enum):
    """Canonical standby lifecycle failure and fallback event kinds."""

    SPAWN_FAILED = "spawn_failed"
    CLAIM_DEAD = "claim_dead"
    COLD_FALLBACK = "cold_fallback"


class StandbyEventCounters:
    """Thread-safe counters and bounded diagnostic log for standby pool operations."""

    def __init__(self, *, max_diagnostics: int = _DEFAULT_MAX_DIAGNOSTICS) -> None:
        if isinstance(max_diagnostics, bool) or max_diagnostics <= 0:
            raise ValueError("max_diagnostics must be a positive integer")
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {kind.value: 0 for kind in StandbyEventKind}
        self._diagnostics: deque[dict[str, object]] = deque(maxlen=max_diagnostics)

    def record(self, kind: StandbyEventKind | str) -> int:
        """Increment counter for a validated standby event kind and return updated count."""
        if not isinstance(kind, (StandbyEventKind, str)):
            raise ValueError(f"unknown standby event kind: {kind!r}")
        event_kind = StandbyEventKind(kind)
        with self._lock:
            next_val = self._counts[event_kind.value] + 1
            self._counts[event_kind.value] = next_val
            return next_val

    def snapshot(self) -> dict[str, int]:
        """Return an isolated snapshot of all standby event counters."""
        with self._lock:
            return {kind.value: self._counts[kind.value] for kind in StandbyEventKind}

    def record_diagnostic(self, payload: Mapping[str, object]) -> None:
        """Store a sanitized copy of a diagnostic payload in the bounded ring buffer."""
        sanitized = {k: v for k, v in payload.items() if k not in _FORBIDDEN_KEYS}
        with self._lock:
            self._diagnostics.append(sanitized)

    def recent_diagnostics(self) -> list[dict[str, object]]:
        """Return copies of recent sanitized diagnostic payloads."""
        with self._lock:
            return [dict(item) for item in self._diagnostics]

    def reset(self) -> None:
        """Reset all event counters and clear stored diagnostics."""
        with self._lock:
            for kind in StandbyEventKind:
                self._counts[kind.value] = 0
            self._diagnostics.clear()


_STANDBY_EVENTS = StandbyEventCounters()


def get_standby_events() -> StandbyEventCounters:
    """Return the process-wide standby event counters singleton."""
    return _STANDBY_EVENTS
