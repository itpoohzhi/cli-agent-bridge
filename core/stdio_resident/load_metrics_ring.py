"""Pure L1 bounded telemetry ring: fixed-capacity samples, O(1) record."""

from __future__ import annotations

import math
import threading
from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from core.turn_outcome_contract import TurnOutcomeKind

__all__ = [
    "DEFAULT_RING_CAPACITY",
    "MAX_RING_CAPACITY",
    "MIN_RING_CAPACITY",
    "LoadMetricsRing",
    "LoadMetricsSnapshot",
    "TurnMetricSample",
    "clamp_ring_capacity",
]

MIN_RING_CAPACITY: Final[int] = 16
MAX_RING_CAPACITY: Final[int] = 8192
DEFAULT_RING_CAPACITY: Final[int] = 512


def clamp_ring_capacity(capacity: int) -> int:
    """Clamp ``capacity`` into the supported ring bounds."""
    return max(MIN_RING_CAPACITY, min(capacity, MAX_RING_CAPACITY))


@dataclass(frozen=True, slots=True)
class TurnMetricSample:
    """One turn's telemetry."""

    wall_ms: float
    visible_ttft_ms: float | None = None
    standby_hit: bool = False
    outcome_kind: TurnOutcomeKind = "ok"
    rss_mb: float | None = None
    pid_count: int | None = None
    fd_count: int | None = None


@dataclass(frozen=True, slots=True)
class LoadMetricsSnapshot:
    """Aggregates over the current window plus lifetime counters."""

    sample_count: int
    total_recorded: int
    capacity: int
    wall_p50_ms: float | None
    wall_p95_ms: float | None
    visible_ttft_p50_ms: float | None
    visible_ttft_p95_ms: float | None
    standby_hits: int
    standby_misses: int
    standby_hit_rate: float
    max_rss_mb: float | None
    max_pid_count: int | None
    max_fd_count: int | None
    outcome_counts: tuple[tuple[str, int], ...]

    def to_log_fields(self) -> dict[str, object]:
        """Return the allowlisted, JSON-friendly log fields."""
        return {
            "sample_count": self.sample_count,
            "total_recorded": self.total_recorded,
            "capacity": self.capacity,
            "wall_p50_ms": self.wall_p50_ms,
            "wall_p95_ms": self.wall_p95_ms,
            "visible_ttft_p50_ms": self.visible_ttft_p50_ms,
            "visible_ttft_p95_ms": self.visible_ttft_p95_ms,
            "standby_hits": self.standby_hits,
            "standby_misses": self.standby_misses,
            "standby_hit_rate": self.standby_hit_rate,
            "max_rss_mb": self.max_rss_mb,
            "max_pid_count": self.max_pid_count,
            "max_fd_count": self.max_fd_count,
            "outcome_counts": dict(self.outcome_counts),
        }


def _clean_float(value: float | None) -> float | None:
    """Drop non-finite values and clamp finite ones to ``>= 0.0``."""
    if value is None or not math.isfinite(value):
        return None
    return max(0.0, float(value))


def _clean_count(value: int | None) -> int | None:
    """Clamp an optional counter to ``>= 0``."""
    return None if value is None else max(0, value)


def _sanitize(sample: TurnMetricSample) -> TurnMetricSample:
    """Return a safe copy; an unusable ``wall_ms`` becomes NaN and is skipped later."""
    wall_ms = _clean_float(sample.wall_ms)
    return TurnMetricSample(
        wall_ms=math.nan if wall_ms is None else wall_ms,
        visible_ttft_ms=_clean_float(sample.visible_ttft_ms),
        standby_hit=sample.standby_hit,
        outcome_kind=sample.outcome_kind,
        rss_mb=_clean_float(sample.rss_mb),
        pid_count=_clean_count(sample.pid_count),
        fd_count=_clean_count(sample.fd_count),
    )


def _nearest_rank(ordered: Sequence[float], percent: int) -> float | None:
    """Nearest-rank percentile of an ascending sequence (integer arithmetic)."""
    if not ordered:
        return None
    rank = (percent * len(ordered) + 99) // 100
    return ordered[max(1, rank) - 1]


def _max_float(values: Iterable[float | None]) -> float | None:
    return max((value for value in values if value is not None), default=None)


def _max_int(values: Iterable[int | None]) -> int | None:
    return max((value for value in values if value is not None), default=None)


def _count_outcomes(window: Sequence[TurnMetricSample]) -> tuple[tuple[str, int], ...]:
    counts: Counter[str] = Counter()
    for sample in window:
        counts[sample.outcome_kind] += 1
    return tuple(sorted(counts.items()))


class LoadMetricsRing:
    """Thread-safe single owner of the bounded sample window."""

    def __init__(self, capacity: int = DEFAULT_RING_CAPACITY) -> None:
        self._capacity: int = clamp_ring_capacity(capacity)
        self._samples: deque[TurnMetricSample] = deque(maxlen=self._capacity)
        self._lock: threading.Lock = threading.Lock()
        self._total_recorded: int = 0
        self._standby_hits: int = 0
        self._standby_misses: int = 0

    @property
    def capacity(self) -> int:
        """Effective (clamped) window capacity."""
        return self._capacity

    @property
    def total_recorded(self) -> int:
        """Lifetime number of recorded samples, including evicted ones."""
        with self._lock:
            return self._total_recorded

    def record(self, sample: TurnMetricSample) -> None:
        """Record one sample in O(1), evicting the oldest when full."""
        clean = _sanitize(sample)
        with self._lock:
            self._total_recorded += 1
            if clean.standby_hit:
                self._standby_hits += 1
            else:
                self._standby_misses += 1
            self._samples.append(clean)

    def snapshot(self) -> LoadMetricsSnapshot:
        """Copy state under the lock, then aggregate outside of it."""
        with self._lock:
            window = tuple(self._samples)
            total = self._total_recorded
            hits = self._standby_hits
            misses = self._standby_misses
        walls = sorted(s.wall_ms for s in window if math.isfinite(s.wall_ms))
        ttfts = sorted(s.visible_ttft_ms for s in window if s.visible_ttft_ms is not None)
        attempts = hits + misses
        return LoadMetricsSnapshot(
            sample_count=len(window),
            total_recorded=total,
            capacity=self._capacity,
            wall_p50_ms=_nearest_rank(walls, 50),
            wall_p95_ms=_nearest_rank(walls, 95),
            visible_ttft_p50_ms=_nearest_rank(ttfts, 50),
            visible_ttft_p95_ms=_nearest_rank(ttfts, 95),
            standby_hits=hits,
            standby_misses=misses,
            standby_hit_rate=hits / attempts if attempts else 0.0,
            max_rss_mb=_max_float(s.rss_mb for s in window),
            max_pid_count=_max_int(s.pid_count for s in window),
            max_fd_count=_max_int(s.fd_count for s in window),
            outcome_counts=_count_outcomes(window),
        )
