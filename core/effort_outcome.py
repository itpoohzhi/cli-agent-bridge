"""Pure effort outcome calculation and presentation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EffortOutcome:
    requested: str
    logical: str
    source: str
    effective: str
    stripped: bool
    degraded: bool
    reason: str


def build_effort_outcome(
    requested: str,
    *,
    logical: str,
    source: str,
    cli_supported: bool,
) -> EffortOutcome:
    """Describe whether the CLI can honor the logical effort."""
    stripped = logical != "off" and not cli_supported
    return EffortOutcome(
        requested=requested,
        logical=logical,
        source=source,
        effective="off" if stripped else logical,
        stripped=stripped,
        degraded=stripped,
        reason="capability_effort_unsupported" if stripped else "",
    )


def _safe_token(value: str) -> str:
    """Keep header and log values free of control characters."""
    if not value:
        return ""
    if not value.isascii():
        return "invalid"
    if not all(char.isalnum() or char in "._-" for char in value):
        return "invalid"
    return value


def wire_headers(outcome: EffortOutcome) -> dict[str, str]:
    """Serialize an outcome as safe HTTP header values."""
    return {
        "X-Effort-Requested": _safe_token(outcome.requested),
        "X-Effort-Effective": _safe_token(outcome.effective),
        "X-Effort-Degraded": str(outcome.degraded).lower(),
        "X-Effort-Stripped": str(outcome.stripped).lower(),
    }


def log_suffix(outcome: EffortOutcome) -> str:
    """Serialize effort fields for a single-line log entry."""
    return (
        f"effort_requested={_safe_token(outcome.requested)} "
        f"effort_logical={_safe_token(outcome.logical)} "
        f"effort_source={_safe_token(outcome.source)} "
        f"effort_effective={_safe_token(outcome.effective)} "
        f"effort_stripped={str(outcome.stripped).lower()} "
        f"effort_degraded={str(outcome.degraded).lower()} "
        f"effort_reason={_safe_token(outcome.reason)}"
    )
