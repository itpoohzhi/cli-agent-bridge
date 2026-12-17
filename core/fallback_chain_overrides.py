"""Pure validation and request overrides for declarative fallback chains."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from core.effort_policy import EFFORT_ORDER


class _CandidateOverrides(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def effort_override(self) -> str | None: ...


class _ChainOverrides(Protocol):
    @property
    def candidates(self) -> tuple[_CandidateOverrides, ...]: ...

    @property
    def disabled_target(self) -> str: ...

    @property
    def effort_override(self) -> str | None: ...


def parse_effort_override(raw: object, context: str) -> str | None:
    """Normalize canonical effort levels; reject invalid configuration at load."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{context} effort_override must be a canonical effort string")
    value = raw.strip().lower()
    if not value:
        return None
    if value not in EFFORT_ORDER:
        raise ValueError(f"{context} effort_override must be one of {EFFORT_ORDER}")
    return value


def resolve_effective_effort_override(
    chain_override: str | None, candidate_override: str | None
) -> str | None:
    """An explicit candidate override takes precedence over the chain."""
    return candidate_override if candidate_override is not None else chain_override


def build_candidate_request(
    request: Mapping[str, object], target_model: str, effort_override: str | None
) -> dict[str, object]:
    """Copy the request and apply the configured effort without conflicting fields."""
    result = {**request, "model": target_model}
    if effort_override is not None:
        result["reasoning_effort"] = effort_override
        _ = result.pop("reasoning", None)
    return result


def apply_fallback_overrides(
    request: Mapping[str, object],
    chain: _ChainOverrides | None,
    candidate: _CandidateOverrides | None = None,
) -> dict[str, object]:
    """Build either a candidate attempt or a direct disabled-target request."""
    if chain is None:
        return build_candidate_request(request, str(request["model"]), None)
    target = candidate.model if candidate is not None else chain.disabled_target
    if candidate is None:
        candidate = next((c for c in chain.candidates if c.model == target), None)
    effort = resolve_effective_effort_override(
        chain.effort_override,
        candidate.effort_override if candidate is not None else None,
    )
    return build_candidate_request(request, target, effort)
