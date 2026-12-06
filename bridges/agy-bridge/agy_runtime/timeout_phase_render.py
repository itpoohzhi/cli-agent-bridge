"""Render timeout responses for stream and legacy callers."""

from __future__ import annotations

from collections.abc import Mapping

from core.stream_deadline_contract import parse_seconds, timeout_phase_for


def _field(out: object, name: str, default: object = None) -> object:
    if isinstance(out, Mapping):
        return out.get(name, default)
    return getattr(out, name, default)


def _phase(out: object) -> str:
    explicit = _field(out, "timeout_phase")
    if explicit:
        return str(explicit)
    try:
        phase = timeout_phase_for(out)
    except (TypeError, ValueError, AttributeError):
        phase = None
    return str(phase or "first_event_timeout")


def _limit(out: object, default_limit: float, phase: str) -> float:
    phase_field = {
        "first_event_timeout": "first_event_timeout_s",
        "idle_timeout": "idle_timeout_s",
        "safety_cap": "safety_cap_s",
    }.get(phase, "timeout_s")
    candidate = _field(out, "timeout_limit_s")
    if candidate is None:
        candidate = _field(out, phase_field, default_limit)
    try:
        value = float(parse_seconds(candidate))
        if 0 < value < float("inf"):
            return value
    except (TypeError, ValueError, OverflowError):
        pass
    return float(default_limit)


def timeout_error_body(
    out: object = None,
    default_limit: float = 120.0,
    *,
    timeout_phase: str | None = None,
    message: str | None = None,
) -> dict[str, object]:
    phase = timeout_phase or _phase(out)
    limit = _limit(out, default_limit, phase)
    return {
        "message": (
            message if message is not None
            else f"agy timed out after {limit:g}s (phase={phase})"
        ),
        "type": "timeout",
        "code": 504,
        "timeout_phase": phase,
    }
