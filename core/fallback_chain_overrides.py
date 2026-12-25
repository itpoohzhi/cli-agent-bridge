"""Pure validation, request preparation, and admission accounting for fallback chains."""

from __future__ import annotations

import math
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypedDict, Unpack, cast

from core import fallback_admission as _adm
from core import multimodal_input_policy as _mm
from core.effort_policy import EFFORT_ORDER
from core.output_budget_policy import OutputBudgetOptions, resolve_output_budget

ADMISSION_REJECTION_REASONS: frozenset[str] = frozenset(
    (
        "context_overflow context_window_exceeded context_budget_exhausted "
        + "image_unsupported image_limit_exceeded quota_quarantined cost_disallowed"
    ).split()
)
LOCAL_SKIP_REASONS: frozenset[str] = ADMISSION_REJECTION_REASONS | frozenset(
    "blocked penalized notes_blocked permission_denied no_http_transport".split()
)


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


class _AliasCandidate(_CandidateOverrides, Protocol):
    @property
    def cost_class(self) -> str: ...
    @property
    def context_window(self) -> int: ...


class _AliasChain(Protocol):
    @property
    def candidates(self) -> tuple[_AliasCandidate, ...]: ...
    @property
    def declared_context_window(self) -> int: ...
    @property
    def strip_images(self) -> bool: ...
    @property
    def max_images(self) -> int | None: ...
    @property
    def default_output_tokens(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class PreparedAliasRequest:
    """Immutable prepared request copy and structural admission metadata."""

    payload: dict[str, object]
    image_count: int
    omitted_image_count: int
    retained_image_count: int
    estimated_input_tokens: int
    estimate_provenance: str
    effective_output_limit: int | None
    budget_error_code: str | None = None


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
    cand_eff = candidate.effort_override if candidate is not None else None
    effort = resolve_effective_effort_override(chain.effort_override, cand_eff)
    return build_candidate_request(request, target, effort)


def _pos(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _field_and_key(payload: Mapping[str, object]) -> tuple[str, bool]:
    ex = payload.get("extra_body")
    srcs = (
        (payload, cast(Mapping[str, object], ex))
        if isinstance(ex, Mapping)
        else (payload,)
    )
    k1, k2 = "max_tokens", "max_completion_tokens"
    has_key = any(k in s for s in srcs for k in (k1, k2))
    mt, mct = any(_pos(s.get(k1)) for s in srcs), any(_pos(s.get(k2)) for s in srcs)
    return (k2 if mct and not mt else k1), has_key


def _budget_opts(
    payload: Mapping[str, object], chain: _AliasChain, tokens: int, win: int
) -> OutputBudgetOptions:
    field, has_key = _field_and_key(payload)
    cap = chain.default_output_tokens
    opts: OutputBudgetOptions = {
        "context_window": win,
        "input_upper_bound": tokens,
        "bound_provenance": "structural",
        "is_compaction": chain.strip_images,
        "output_field": field,
        "disable_injection": (not has_key) or cap is None,
    }
    if cap is not None:
        opts["route_output_cap"] = cap
        if chain.strip_images:
            opts["compaction_output_default"] = cap
    if win <= 65536 and "BRIDGE_DEFAULT_SAFETY_MARGIN" not in os.environ:
        opts["safety_margin"] = 0
    return opts


class FallbackOverrideOptions(TypedDict, total=False):
    chars_per_token: float | None
    target_model: str | None
    allow_paid: bool
    exhausted_status_code: int
    estimate_provenance: str


def prepare_alias_request(
    request: Mapping[str, object],
    alias: str,
    chain: _AliasChain | None,
    **options: Unpack[FallbackOverrideOptions],
) -> PreparedAliasRequest:
    """Prepare a non-mutated alias request copy with multimodal and budget policy."""
    if chain is None:
        return PreparedAliasRequest(dict(request), 0, 0, 0, 0, "unknown", None)
    cpt, target = options.get("chars_per_token"), options.get("target_model")
    est: _mm.EstimateOptions = {} if cpt is None else {"chars_per_token": cpt}
    mm = _mm.prepare_multimodal_compaction_request(
        request, alias=alias, strip_images=chain.strip_images, **est
    )
    wins = (c.context_window for c in chain.candidates if target in (None, c.model))
    win = max(wins, default=chain.declared_context_window)
    dec = resolve_output_budget(
        mm.payload, **_budget_opts(mm.payload, chain, mm.estimated_input_tokens, win)
    )
    return PreparedAliasRequest(
        dec.payload, mm.image_count, mm.omitted_image_count, mm.retained_image_count,
        mm.estimated_input_tokens, mm.estimate_provenance, dec.effective_output_limit, dec.error_code,
    )


def _why(
    c: _AliasCandidate, ch: _AliasChain, p: PreparedAliasRequest, paid: bool
) -> str | None:
    if c.cost_class == "paid" and not paid:
        return "cost_disallowed"
    if ch.max_images is not None and p.retained_image_count > ch.max_images:
        return "image_limit_exceeded"
    if p.budget_error_code == "context_budget_exhausted":
        return "context_budget_exhausted"
    out_tok = p.effective_output_limit or ch.default_output_tokens or 0
    if p.estimated_input_tokens + out_tok > c.context_window:
        return "context_window_exceeded"
    return None


def collect_local_rejections(
    chain: _AliasChain,
    prep: PreparedAliasRequest,
    selected: Collection[str],
    blocked: Collection[str],
    **options: Unpack[FallbackOverrideOptions],
) -> list[dict[str, object]]:
    """Record local pre-selection exclusions separately from network attempts."""
    out: list[dict[str, object]] = []
    hs, ap = bool(selected), bool(options.get("allow_paid", False))
    for c in chain.candidates:
        if c.model in selected:
            continue
        w = "quota_quarantined" if c.model in blocked else (_why(c, chain, prep, ap) or (None if hs else "context_window_exceeded"))
        if w is not None:
            out.append({"candidate": c.model, "reason": w, "local": True})
    return out


def network_attempt_count(attempts: Sequence[tuple[str, str]]) -> int:
    """Count only real upstream attempts, excluding local skips and rejections."""
    return sum(reason not in LOCAL_SKIP_REASONS for _, reason in attempts)


def retry_after_seconds(
    retry_at: Sequence[float], now: float, default_s: float, max_s: float
) -> int:
    """Compute bounded Retry-After seconds from recorded retry deadlines."""
    rem = [d - now for d in retry_at if d > now]
    secs = math.ceil(min(min(rem, default=default_s), max_s))
    return max(1, min(secs, int(max_s)) if max_s >= 1 else secs)


def build_dispatch_admission_report(
    alias: str,
    attempts: Sequence[tuple[str, str]],
    rejections: Sequence[Mapping[str, object]],
    estimate_provenance: str = "unknown",
) -> _adm.FallbackAdmissionReport:
    """Build an admission report separating local exclusions from network attempts."""
    adm = ADMISSION_REJECTION_REASONS
    extra = [
        {"candidate": m, "reason": r, "local": True} for m, r in attempts if r in adm
    ]
    q_fails = sum(r in ("429_quota", "http_429") for _, r in attempts)
    net, prov = network_attempt_count(attempts), estimate_provenance
    return _adm.build_fallback_admission_report(
        alias, [*rejections, *extra], net, prov, network_quota_failures=q_fails
    )


def _is_quota(
    attempts: Sequence[tuple[str, str]], rep: _adm.FallbackAdmissionReport
) -> bool:
    if rep.network_quota_failures > 0:
        return True
    if not attempts or any(r != "blocked" for _, r in attempts):
        return False
    return all(e.get("reason") == "quota_quarantined" for e in rep.candidate_rejections)


def build_exhausted_result(
    alias: str,
    attempts: Sequence[tuple[str, str]],
    rejections: Sequence[Mapping[str, object]],
    **options: Unpack[FallbackOverrideOptions],
) -> tuple[int, int, dict[str, object]]:
    """Compute exhausted HTTP status, network attempt count and error payload."""
    code = options.get("exhausted_status_code", 429)
    prov = options.get("estimate_provenance", "unknown")
    rep = build_dispatch_admission_report(alias, attempts, rejections, prov)
    quota, adm = _is_quota(attempts, rep), ADMISSION_REJECTION_REASONS
    rows = [{"model": m, "class": r} for m, r in attempts if r not in adm]
    err: dict[str, object] = {
        "message": "No eligible fallback candidate succeeded",
        "type": "rate_limit_error" if quota else "service_unavailable_error",
        "code": "fallback_chain_exhausted",
        "attempts": rows,
        "candidate_rejections": [dict(e) for e in rep.candidate_rejections],
    }
    return (code if quota else 503), rep.network_attempts, {"error": err}
