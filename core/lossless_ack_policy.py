"""Pure Phase A ACK policy: sliding idle window, flag/timeout resolution (W1).

No I/O, no threads, no process-global state: ``env`` is always an argument.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final

from core.lossless_contracts import DEFAULT_KILL_GRACE_S
from core.lossless_delivery_policy import (
    CFG_CHUNK_ACK_TIMEOUT_S,
    CFG_FINAL_TURN_IDLE_TIMEOUT_S,
    CHUNK_ACK_TIMEOUT_BOUNDS,
    DEFAULT_CHUNK_ACK_TIMEOUT_S,
    DEFAULT_FINAL_TURN_IDLE_TIMEOUT_S,
    ENV_CHUNK_ACK_TIMEOUT_S,
    ENV_FINAL_TURN_IDLE_TIMEOUT_S,
    FINAL_TURN_IDLE_TIMEOUT_BOUNDS,
    MAX_ACK_PHASE_DEADLINE_S,
    ack_phase_deadline_s,
    parse_timeout,
)

ENV_ACK_SLIDING_ENABLED: Final[str] = "AGY_BRIDGE_LOSSLESS_ACK_SLIDING_ENABLED"
CFG_ACK_SLIDING_ENABLED: Final[str] = "lossless_ack_sliding_enabled"
ENV_FAILURE_DETAIL_ENABLED: Final[str] = "AGY_BRIDGE_LOSSLESS_FAILURE_DETAIL_ENABLED"
CFG_FAILURE_DETAIL_ENABLED: Final[str] = "lossless_failure_detail_enabled"
RESOLUTION_ORDER: Final[tuple[str, str, str]] = ("env", "dynamic", "default")

_TRUE_WORDS: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


def _parse_bool(raw: object) -> bool | None:
    """Parse a bool or a bool-like string; ``None`` means invalid/empty."""
    if isinstance(raw, bool):
        return raw
    if not isinstance(raw, str):
        return None
    word = raw.strip().lower()
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    return None


def resolve_bool_flag(
    env: Mapping[str, str],
    dynamic_cfg: Mapping[str, object] | None,
    env_key: str,
    cfg_key: str,
    *,
    default: bool = True,
) -> tuple[bool, str]:
    """Resolve ``env > dynamic > default``; invalid layers fall through."""
    cfg: Mapping[str, object] = dynamic_cfg if isinstance(dynamic_cfg, Mapping) else {}
    env_val = _parse_bool(env.get(env_key))
    if env_val is not None:
        return env_val, "env"
    cfg_val = _parse_bool(cfg.get(cfg_key))
    if cfg_val is not None:
        return cfg_val, "dynamic"
    return default, "default"


def ack_sliding_enabled(
    env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None = None
) -> bool:
    """Kill-switch for sliding ACK window (default ON)."""
    return resolve_bool_flag(
        env, dynamic_cfg, ENV_ACK_SLIDING_ENABLED, CFG_ACK_SLIDING_ENABLED
    )[0]


def failure_detail_enabled(
    env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None = None
) -> bool:
    """Kill-switch for structured failure detail (default ON)."""
    return resolve_bool_flag(
        env, dynamic_cfg, ENV_FAILURE_DETAIL_ENABLED, CFG_FAILURE_DETAIL_ENABLED
    )[0]


def resolve_timeout_with_source(
    env_raw: object,
    cfg_raw: object,
    default: float,
    bounds: tuple[float, float],
) -> tuple[float, str]:
    """Pick the first valid positive layer, clamp it, and report its source."""
    layers = (("env", env_raw), ("dynamic", cfg_raw), ("default", default))
    for source, raw in layers:
        parsed = parse_timeout(raw)
        if parsed is not None:
            return max(bounds[0], min(bounds[1], parsed)), source
    return bounds[0], "default"


def resolve_timeouts_snapshot(
    env: Mapping[str, str], dynamic_cfg: Mapping[str, object] | None = None
) -> dict[str, object]:
    """JSON-serializable view for ``/health.lossless_timeouts`` and startup log."""
    cfg: Mapping[str, object] = dynamic_cfg if isinstance(dynamic_cfg, Mapping) else {}
    ack_s, ack_src = resolve_timeout_with_source(
        env.get(ENV_CHUNK_ACK_TIMEOUT_S),
        cfg.get(CFG_CHUNK_ACK_TIMEOUT_S),
        DEFAULT_CHUNK_ACK_TIMEOUT_S,
        CHUNK_ACK_TIMEOUT_BOUNDS,
    )
    idle_s, idle_src = resolve_timeout_with_source(
        env.get(ENV_FINAL_TURN_IDLE_TIMEOUT_S),
        cfg.get(CFG_FINAL_TURN_IDLE_TIMEOUT_S),
        DEFAULT_FINAL_TURN_IDLE_TIMEOUT_S,
        FINAL_TURN_IDLE_TIMEOUT_BOUNDS,
    )
    return {
        "chunk_ack_timeout_s": ack_s,
        "chunk_ack_timeout_source": ack_src,
        "chunk_ack_timeout_bounds_s": list(CHUNK_ACK_TIMEOUT_BOUNDS),
        "final_turn_idle_timeout_s": idle_s,
        "final_turn_idle_timeout_source": idle_src,
        "final_turn_idle_timeout_bounds_s": list(FINAL_TURN_IDLE_TIMEOUT_BOUNDS),
        "ack_sliding_enabled": ack_sliding_enabled(env, cfg),
        "failure_detail_enabled": failure_detail_enabled(env, cfg),
        "ack_phase_ceiling_s": MAX_ACK_PHASE_DEADLINE_S,
        "resolution_order": list(RESOLUTION_ORDER),
    }


def is_progress_line(raw_line: object) -> bool:
    """Any non-blank upstream line counts as liveness progress."""
    return isinstance(raw_line, str) and bool(raw_line.strip())


def compute_phase_deadline(
    *,
    phase_start: float,
    n_chunks: int,
    idle_window_s: float,
    kill_grace_s: float = DEFAULT_KILL_GRACE_S,
) -> float:
    """Absolute Phase A deadline, capped by ``MAX_ACK_PHASE_DEADLINE_S``."""
    return phase_start + ack_phase_deadline_s(n_chunks, idle_window_s, kill_grace_s)


@dataclass(frozen=True, slots=True)
class AckWaitPlan:
    """Immutable state of one ACK wait; all times are monotonic timestamps."""

    idle_window_s: float
    per_ack_ceiling_s: float
    phase_deadline: float
    ack_deadline: float
    sliding_enabled: bool = True
    sliding_resets: int = 0
    had_progress: bool = False

    @classmethod
    def start(
        cls,
        *,
        now: float,
        idle_window_s: float,
        phase_deadline: float,
        per_ack_max_s: float = CHUNK_ACK_TIMEOUT_BOUNDS[1],
        sliding_enabled: bool = True,
    ) -> AckWaitPlan:
        """Begin an ACK wait.

        ``idle_window_s`` is preserved as given (callers clamp via the timeout
        resolvers); a non-finite or non-positive value falls back to the lower
        timeout bound so the plan always makes forward progress.
        """
        idle = float(idle_window_s)
        if not math.isfinite(idle) or idle <= 0:
            idle = CHUNK_ACK_TIMEOUT_BOUNDS[0]
        if not sliding_enabled:  # legacy fixed per-ACK window, no phase clamp
            return cls(
                idle_window_s=idle,
                per_ack_ceiling_s=now + idle,
                phase_deadline=phase_deadline,
                ack_deadline=now + idle,
                sliding_enabled=False,
            )
        per_ack_cap = min(CHUNK_ACK_TIMEOUT_BOUNDS[1], float(per_ack_max_s))
        ceiling = min(now + per_ack_cap, phase_deadline)
        return cls(
            idle_window_s=idle,
            per_ack_ceiling_s=ceiling,
            phase_deadline=phase_deadline,
            ack_deadline=min(now + idle, ceiling, phase_deadline),
            sliding_enabled=True,
        )

    def current_deadline(self) -> float:
        """Effective deadline; legacy (sliding OFF) ignores the phase ceiling."""
        if not self.sliding_enabled:
            return self.ack_deadline
        return min(self.ack_deadline, self.per_ack_ceiling_s, self.phase_deadline)

    def on_progress(self, now: float, raw_line: str | None = None) -> AckWaitPlan:
        """Register upstream activity; slide the window when allowed."""
        if raw_line is not None and not is_progress_line(raw_line):
            return self
        if not self.sliding_enabled:
            return replace(self, had_progress=True)
        candidate = min(
            now + self.idle_window_s, self.per_ack_ceiling_s, self.phase_deadline
        )
        if candidate > self.ack_deadline:
            return replace(
                self,
                ack_deadline=candidate,
                sliding_resets=self.sliding_resets + 1,
                had_progress=True,
            )
        return replace(self, had_progress=True)

    def is_phase_exhausted(self, now: float) -> bool:
        """Whether the whole Phase A budget is spent (sliding mode only)."""
        return self.sliding_enabled and now >= self.phase_deadline
