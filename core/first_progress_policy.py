from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from core.stream_deadline_contract import (
    AdmissionInput,
    DeadlineInputs,
    admit_attempts,
    resolve_deadlines,
)


@dataclass(frozen=True)
class FirstProgressSnapshot:
    enabled: bool
    policy_revision: str
    header_override_s: float | None
    baseline_first_event_s: float
    baseline_idle_s: float
    baseline_safety_cap_s: float
    effective_first_event_s: float
    admitted_attempts: int
    clamp_reason: str | None
    attach_preserves_existing_budget: bool = True


def env_bool(
    environ: Mapping[str, str],
    names: tuple[str, ...],
    default: bool,
) -> bool:
    for name in names:
        value = environ.get(name)
        if value is None:
            continue
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        return default
    return default


def is_header_feature_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    return env_bool(
        os.environ if environ is None else environ,
        ("BRIDGE_FIRST_PROGRESS_HEADER_ENABLED",),
        False,
    )


def bind_first_progress_snapshot(
    inputs: DeadlineInputs,
    *,
    header_override_s: float | None,
    enabled: bool,
    total_budget_s: float,
    reserve_s: float = 45.0,
    backoff_cap_s: float = 0.0,
    requested_attempts: int = 1,
    policy_revision: str = "v1",
) -> FirstProgressSnapshot:
    baseline = resolve_deadlines(inputs)
    override = header_override_s if enabled else None
    effective_first = (
        baseline.first_event_s
        if override is None
        else min(override, baseline.safety_cap_s)
    )
    admission = admit_attempts(
        AdmissionInput(
            total_budget_s=total_budget_s,
            reserve_s=reserve_s,
            backoff_cap_s=backoff_cap_s,
            requested_attempts=requested_attempts,
            first_event_s=effective_first,
        )
    )
    return FirstProgressSnapshot(
        enabled=enabled,
        policy_revision=policy_revision,
        header_override_s=override,
        baseline_first_event_s=baseline.first_event_s,
        baseline_idle_s=baseline.idle_s,
        baseline_safety_cap_s=baseline.safety_cap_s,
        effective_first_event_s=admission.effective_first_event_s,
        admitted_attempts=admission.admitted_attempts,
        clamp_reason=(
            admission.reason
            if admission.reason == "first_event_exceeds_total"
            else None
        ),
    )
