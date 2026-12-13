"""Admit AGY requests using a scoped live catalog and static fallback."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from agy_runtime.capability_guard import capability_policy_v2_enabled
from core.agy_catalog_probe import (
    EFFORT_SUFFIXES,
    AgyCatalogProbe,
    CatalogScope,
)
from core.effortless_policy import effort_cli_args, resolve_request_effort


@dataclass(frozen=True, slots=True)
class CatalogAdmission:
    allowed: bool
    http_status: int | None
    error_type: str | None
    reason: str | None
    effective_effort: str | None
    effort_source: str
    cli_effort_args: tuple[str, ...]
    catalog_status: str


def _live_policy(
    efforts: tuple[str, ...], static_policy: Mapping[str, object]
) -> Mapping[str, object]:
    default = static_policy.get("default_effort")
    return {
        "efforts": efforts,
        "default_effort": (
            "off"
            if efforts == ("off",)
            else default if isinstance(default, str) and default else "high"
        ),
    }


def _resolve_admission(
    requested_effort: str | None,
    policy: Mapping[str, object],
    catalog_status: str,
    error_source: str,
) -> CatalogAdmission:
    decision = resolve_request_effort(
        requested_effort, policy, ("off", *EFFORT_SUFFIXES)
    )
    if decision.error:
        return CatalogAdmission(
            allowed=False,
            http_status=400,
            error_type="unsupported_reasoning_effort",
            reason=decision.error,
            effective_effort=None,
            effort_source=error_source,
            cli_effort_args=(),
            catalog_status=catalog_status,
        )
    return CatalogAdmission(
        allowed=True,
        http_status=None,
        error_type=None,
        reason=None,
        effective_effort=decision.effort,
        effort_source=decision.source or "default",
        cli_effort_args=tuple(effort_cli_args(decision.effort)),
        catalog_status=catalog_status,
    )


def admit_agy_request(
    *,
    model_id: str,
    requested_effort: str | None,
    scope: CatalogScope,
    probe: AgyCatalogProbe,
    static_policy: Mapping[str, object],
) -> CatalogAdmission:
    """Validate availability and resolve effort against the observed scope."""
    obs = probe.get(scope)
    if capability_policy_v2_enabled() and (
        obs.status != "ok" or model_id not in obs.efforts_by_model
    ):
        stale = probe.get_stale_observation(scope)
        if stale is not None and static_policy:
            efforts = stale.efforts_by_model.get(model_id)
            policy = _live_policy(efforts, static_policy) if efforts else static_policy
            return _resolve_admission(
                requested_effort, policy, "stale",
                "live_catalog" if efforts else "static_policy",
            )
    if obs.status != "ok":
        return _resolve_admission(
            requested_effort, static_policy, obs.status, "static_policy"
        )
    if model_id not in obs.efforts_by_model:
        return CatalogAdmission(
            allowed=False,
            http_status=503,
            error_type="model_unavailable",
            reason=f"model '{model_id}' not advertised by live agy models",
            effective_effort=None,
            effort_source="live_catalog",
            cli_effort_args=(),
            catalog_status="ok",
        )
    return _resolve_admission(
        requested_effort,
        _live_policy(obs.efforts_by_model[model_id], static_policy),
        "ok",
        "live_catalog",
    )
