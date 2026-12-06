"""Pure domain contract for stream deadlines, attempt admission, and timeout phases."""

from __future__ import annotations

from dataclasses import dataclass
import math

__all__ = (
    "AdmissionDecision",
    "AdmissionInput",
    "DeadlineInputs",
    "ResolvedDeadlines",
    "admit_attempts",
    "parse_seconds",
    "resolve_deadlines",
    "timeout_phase_for",
)

_CAP_REASONS: frozenset[str] = frozenset({"cap_expired", "safety_cap"})
_FIRST_EVENT_REASONS: frozenset[str] = frozenset(
    {"first_event_timeout", "first_event"}
)
_IDLE_TIMEOUT_REASONS: frozenset[str] = frozenset({"idle_timeout"})


def parse_seconds(raw: object) -> float | None:
    """Parse a positive finite duration in seconds, or return None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    return value


def _require_positive(name: str, raw: object) -> float:
    parsed = parse_seconds(raw)
    if parsed is None:
        raise ValueError(f"{name} must be a positive finite number")
    return parsed


@dataclass(frozen=True)
class DeadlineInputs:
    """Raw config defaults and optional header overrides for stream deadlines."""

    config_first_event_s: float
    config_idle_s: float
    config_safety_cap_s: float
    header_first_event_s: object = None
    header_idle_s: object = None
    header_safety_cap_s: object = None


@dataclass(frozen=True)
class ResolvedDeadlines:
    """Validated and bounded stream deadlines in seconds."""

    first_event_s: float
    idle_s: float
    safety_cap_s: float


def resolve_deadlines(inputs: DeadlineInputs) -> ResolvedDeadlines:
    """Resolve effective deadlines with header > config precedence and cap bounds."""
    cfg_cap = _require_positive("config_safety_cap_s", inputs.config_safety_cap_s)
    cfg_first = _require_positive("config_first_event_s", inputs.config_first_event_s)
    cfg_idle = _require_positive("config_idle_s", inputs.config_idle_s)

    hdr_cap = parse_seconds(inputs.header_safety_cap_s)
    safety_cap_s = hdr_cap if hdr_cap is not None else cfg_cap

    hdr_first = parse_seconds(inputs.header_first_event_s)
    raw_first = hdr_first if hdr_first is not None else cfg_first
    first_event_s = min(raw_first, safety_cap_s)

    hdr_idle = parse_seconds(inputs.header_idle_s)
    raw_idle = hdr_idle if hdr_idle is not None else cfg_idle
    idle_s = min(raw_idle, safety_cap_s)

    return ResolvedDeadlines(
        first_event_s=first_event_s,
        idle_s=idle_s,
        safety_cap_s=safety_cap_s,
    )


@dataclass(frozen=True)
class AdmissionInput:
    """Budget and retry parameters used to compute admitted attempts."""

    total_budget_s: float
    reserve_s: float
    backoff_cap_s: float
    requested_attempts: int
    first_event_s: float
    pre_output_budget_s: float | None = None


@dataclass(frozen=True)
class AdmissionDecision:
    """Computed attempt count, per-attempt budget, and effective first-event timeout."""

    admitted_attempts: int
    attempt_budget_s: float
    effective_first_event_s: float
    reason: str

    @property
    def admitted(self) -> int:
        return self.admitted_attempts

    @property
    def effective_first(self) -> float:
        return self.effective_first_event_s


def admit_attempts(inp: AdmissionInput) -> AdmissionDecision:
    """Choose the largest attempt count whose per-attempt budget covers first_event_s."""
    total = inp.total_budget_s
    if inp.pre_output_budget_s is not None and inp.pre_output_budget_s > 0.0:
        total = min(total, inp.pre_output_budget_s + inp.reserve_s)

    usable = max(0.0, total - inp.reserve_s)
    backoff = max(0.0, inp.backoff_cap_s)
    requested = max(1, int(inp.requested_attempts))

    for attempts in range(requested, 0, -1):
        attempt_budget = (usable - (attempts - 1) * backoff) / attempts
        if attempt_budget >= inp.first_event_s:
            reason = "ok" if attempts == requested else "attempts_reduced"
            return AdmissionDecision(
                admitted_attempts=attempts,
                attempt_budget_s=attempt_budget,
                effective_first_event_s=inp.first_event_s,
                reason=reason,
            )

    return AdmissionDecision(
        admitted_attempts=1,
        attempt_budget_s=usable,
        effective_first_event_s=min(inp.first_event_s, usable),
        reason="first_event_exceeds_total",
    )


def timeout_phase_for(reason: str, has_progress: bool = False) -> str:
    """Map a watchdog/timeout reason and progress state to a canonical timeout phase."""
    normalized = reason.strip().lower()
    if normalized in _CAP_REASONS:
        return "safety_cap"
    if normalized in _FIRST_EVENT_REASONS:
        return "first_event_timeout"
    if normalized in _IDLE_TIMEOUT_REASONS:
        return "idle_timeout"
    return "idle_timeout" if has_progress else "first_event_timeout"
