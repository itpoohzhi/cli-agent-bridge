"""Immutable admission accounting, independent of routing and quota breakers.

Only explicit quota failures of real network attempts establish exhaustion.
Local quarantine or capability exclusions never count as network attempts.
Report size defaults are configurable with BRIDGE_FALLBACK_REPORT_MAX_REJECTIONS
and BRIDGE_FALLBACK_REPORT_MAX_FIELD_CHARS, or explicit keyword options.
"""

from __future__ import annotations

# pyright: strict

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from types import MappingProxyType
from typing import TypedDict, Unpack, cast

from core.multimodal_input_policy import (
    MultimodalInputEstimate,
    candidate_admission_reason,
    count_input_images,
    estimate_multimodal_input,
    prepare_multimodal_compaction_request,
)
from core.output_budget_policy import OutputBudgetOptions, resolve_output_budget

_PROVENANCE = frozenset(("exact", "tokenizer", "structural", "unknown"))
_LOCAL_REASONS = frozenset(
    (
        "context_overflow",
        "context_window_exceeded",
        "context_budget_exhausted",
        "image_unsupported",
        "image_limit_exceeded",
        "quota_quarantined",
        "cost_disallowed",
    )
)


class AdmissionReportOptions(TypedDict, total=False):
    network_quota_failures: int
    max_rejections: int
    max_field_chars: int


@dataclass(frozen=True, slots=True)
class FallbackAdmissionReport:
    alias: str
    candidate_rejections: tuple[Mapping[str, object], ...]
    network_attempts: int
    is_quota_exhaustion: bool
    estimate_provenance: str
    network_quota_failures: int
    candidate_rejection_count: int
    omitted_rejections: int


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("admission counts must be nonnegative integers")
    return value


DEFAULT_MAX_REJECTIONS = "128"
DEFAULT_MAX_FIELD_CHARS = "128"


def _limit(options: AdmissionReportOptions, key: str, fallback: str) -> int:
    value = options.get(key)
    if value is None:
        value = int(os.environ.get("BRIDGE_FALLBACK_REPORT_" + key.upper(), fallback))
    if not isinstance(value, int) or _count(value) == 0:
        raise ValueError("report limits must be positive integers")
    return value


def _rejection(entry: Mapping[str, object], limit: int) -> Mapping[str, object]:
    if entry.get("local", True) is not True:
        raise ValueError("candidate_rejections must describe local exclusions")
    candidate, reason = entry.get("candidate", ""), entry.get("reason", "unknown")
    if not isinstance(candidate, str) or not isinstance(reason, str):
        raise ValueError("candidate and reason must be strings")
    # Never retain arbitrary diagnostic payloads, headers, image data or bodies.
    return MappingProxyType(
        {
            "candidate": candidate[:limit],
            "reason": reason[:limit] if reason in _LOCAL_REASONS else "unknown"[:limit],
            "local": True,
        }
    )


def build_fallback_admission_report(
    alias: str,
    candidate_rejections: Sequence[Mapping[str, object]],
    network_attempts: int,
    estimate_provenance: str = "unknown",
    **options: Unpack[AdmissionReportOptions],
) -> FallbackAdmissionReport:
    """Snapshot local exclusions separately from actual attempts.

    Exhaustion requires every real attempt to have an explicitly recorded quota
    failure. Unclassified attempts, including successes, prevent that verdict.
    Provenance is a bounded enum: arbitrary diagnostic text becomes unknown.
    """
    attempts = _count(network_attempts)
    quota_failures = _count(options.get("network_quota_failures", 0))
    if quota_failures > attempts:
        raise ValueError("network_quota_failures cannot exceed network_attempts")
    max_rejections = _limit(options, "max_rejections", DEFAULT_MAX_REJECTIONS)
    field_chars = _limit(options, "max_field_chars", DEFAULT_MAX_FIELD_CHARS)
    rejections = tuple(
        _rejection(entry, field_chars)
        for entry in islice(candidate_rejections, max_rejections)
    )
    return FallbackAdmissionReport(
        alias=alias[:field_chars],
        candidate_rejections=rejections,
        network_attempts=attempts,
        is_quota_exhaustion=attempts > 0 and quota_failures == attempts,
        estimate_provenance=estimate_provenance
        if estimate_provenance in _PROVENANCE
        else "unknown",
        network_quota_failures=quota_failures,
        candidate_rejection_count=len(candidate_rejections),
        omitted_rejections=max(0, len(candidate_rejections) - len(rejections)),
    )


_IMG_ON = ("confirmed", "supported", "enabled")
_IMG_KNOWN = (*_IMG_ON, "unsupported", "disabled", "none")
_OUT_KEYS = ("max_tokens", "max_completion_tokens")


class RouteAdmissionOptions(TypedDict, total=False):
    alias: str
    is_compaction: bool
    model_id: str
    enforce_image_support: bool
    enforce_headroom: bool
    sizing_decision: object


def _opt_int(value: object, minimum: int = 1) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
        return value
    return None


def _model_supports_images(model: Mapping[str, object]) -> bool:
    if isinstance(explicit := model.get("supports_images"), bool):
        return explicit
    if isinstance(images := model.get("images"), Mapping):
        raw = cast(Mapping[str, object], images).get("status")
        if (status := str(raw or "").strip().lower()) in _IMG_KNOWN:
            return status in _IMG_ON
    inputs = model.get("input")
    return isinstance(inputs, (list, tuple, set, frozenset)) and "image" in inputs


def _effective_sizing_decision(raw: object) -> object:
    if raw is None or (mode := getattr(raw, "mode", None)) not in (None, "enforce"):
        return None
    return cast(object, getattr(raw, "applied", raw)) if mode == "enforce" else raw


def _is_output_budget_target(model: Mapping[str, object], sizing_decision: object = None) -> bool:
    if bool(model.get("output_budget_injection")):
        return True
    decision = _effective_sizing_decision(sizing_decision)
    return cast(object, getattr(decision, "injection", None)) == "inject"


def _output_field_and_explicit(
    payload: Mapping[str, object], model: Mapping[str, object]
) -> tuple[str, bool, bool]:
    extra = payload.get("extra_body")
    srcs: tuple[Mapping[str, object], ...] = (
        (payload, cast(Mapping[str, object], extra))
        if isinstance(extra, Mapping)
        else (payload,)
    )
    has_mt = any(_opt_int(s.get("max_tokens")) is not None for s in srcs)
    has_mct = any(_opt_int(s.get("max_completion_tokens")) is not None for s in srcs)
    # An explicit `null` is not a client-provided limit: it must not pass as a
    # key present for compaction-suppression purposes (F-003).
    has_key = any(s.get(k) is not None for s in srcs for k in _OUT_KEYS)
    explicit = has_mt or has_mct
    if (mf := model.get("output_field")) in _OUT_KEYS:
        return str(mf), explicit, has_key
    field = "max_completion_tokens" if has_mct and not has_mt else "max_tokens"
    return field, explicit, has_key


def _should_inject_budget(
    payload: Mapping[str, object],
    model: Mapping[str, object],
    options: RouteAdmissionOptions,
    has_key: bool,
) -> bool:
    _ = payload
    if has_key:
        return True
    if options.get("is_compaction", False):
        return False
    return _is_output_budget_target(model, options.get("sizing_decision"))


def _budget_options(
    payload: Mapping[str, object],
    model: Mapping[str, object],
    estimate: MultimodalInputEstimate,
    options: RouteAdmissionOptions,
) -> OutputBudgetOptions:
    ctx, cap = _opt_int(model.get("context_window")), _opt_int(model.get("max_tokens"))
    field, explicit, has_key = _output_field_and_explicit(payload, model)
    compact = bool(options.get("is_compaction", False))
    headroom = bool(options.get("enforce_headroom", True))
    inject = _should_inject_budget(payload, model, options, has_key)
    prov = estimate.estimate_provenance if headroom or compact else "unknown"
    opts: OutputBudgetOptions = {
        "context_window": ctx,
        "route_output_cap": cap,
        "input_upper_bound": estimate.estimated_input_tokens,
        "bound_provenance": prov,
        "is_compaction": compact,
        "output_field": field,
        "disable_injection": not inject,
    }
    if explicit and cap is not None and not compact:
        opts["unknown_bound_output_cap"] = cap
    if (sizing := options.get("sizing_decision")) is not None:
        opts["sizing_decision"] = sizing
    return opts


def evaluate_route_budget_and_modality(
    payload: Mapping[str, object],
    model: Mapping[str, object],
    **options: Unpack[RouteAdmissionOptions],
) -> tuple[dict[str, object], str | None, str | None]:
    """Применяет политику выходного бюджета и мультимодального допуска без мутации входа."""
    alias = str(options.get("alias", ""))
    compact = bool(options.get("is_compaction", False))
    enforce_img = bool(options.get("enforce_image_support", True))
    working: Mapping[str, object] = (
        prepare_multimodal_compaction_request(
            payload, alias=alias, strip_images=True
        ).payload
        if compact and count_input_images(payload) > 0
        else payload
    )
    estimate = estimate_multimodal_input(working)
    decision = resolve_output_budget(
        working, **_budget_options(working, model, estimate, options)
    )
    if decision.error_code is not None:
        return decision.payload, decision.error_code, decision.error_message
    reason = candidate_admission_reason(
        estimate,
        supports_images=_model_supports_images(model) if enforce_img else True,
        max_images=_opt_int(model.get("max_images"), 0),
    )
    if reason is not None:
        return decision.payload, reason, f"route admission rejected request: {reason}"
    return decision.payload, None, None
