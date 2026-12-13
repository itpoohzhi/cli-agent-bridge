"""Чистая проверка запаса токенов для обеих баз компакции."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class CompactionPolicyInput:
    context_window: int
    headroom_tokens: int
    threshold_ratio: float
    retain_ratio: float
    fixed_overhead_tokens: int
    safe_input_cap: int
    max_observed_summary_tokens: int
    safety_buffer_tokens: int


@dataclass(frozen=True)
class CompactionMarginResult:
    base_tokens: int
    trigger_tokens: int
    retain_tokens: int
    shadowed_tokens: int
    safe_margin_overhead: int
    safe_margin_headroom: int
    excess_summary_headroom: int
    is_safe: bool
    rejection_reasons: tuple[str, ...]


def _valid_ratio(value: float) -> bool:
    return type(value) in (int, float) and isfinite(value) and 0 < value < 1


def _invalid_reasons(policy: CompactionPolicyInput) -> tuple[str, ...]:
    budgets = (
        ("context_window", policy.context_window),
        ("headroom_tokens", policy.headroom_tokens),
        ("fixed_overhead_tokens", policy.fixed_overhead_tokens),
        ("safe_input_cap", policy.safe_input_cap),
        ("max_observed_summary_tokens", policy.max_observed_summary_tokens),
        ("safety_buffer_tokens", policy.safety_buffer_tokens),
    )
    reasons = [
        f"{name}: expected a positive integer"
        for name, value in budgets if type(value) is not int or value <= 0
    ]
    if reasons:
        return tuple(reasons)
    if policy.headroom_tokens >= policy.context_window:
        reasons.append("headroom_tokens must be smaller than context_window")
    ratios_valid = all(
        _valid_ratio(value)
        for value in (policy.retain_ratio, policy.threshold_ratio)
    )
    if not ratios_valid:
        reasons.append("ratios must be finite and strictly between zero and one")
    elif policy.retain_ratio >= policy.threshold_ratio:
        reasons.append("retain_ratio must be smaller than threshold_ratio")
    return tuple(reasons)


def _rejected(reasons: tuple[str, ...]) -> CompactionMarginResult:
    return CompactionMarginResult(
        base_tokens=0, trigger_tokens=0, retain_tokens=0, shadowed_tokens=0,
        safe_margin_overhead=0, safe_margin_headroom=0,
        excess_summary_headroom=0, is_safe=False, rejection_reasons=reasons,
    )


def evaluate_compaction_margin(
    policy: CompactionPolicyInput, *, use_effective_base: bool = True,
) -> CompactionMarginResult:
    reasons = _invalid_reasons(policy)
    if reasons:
        return _rejected(reasons)
    base = policy.context_window
    if use_effective_base:
        base -= policy.headroom_tokens
    try:
        trigger = int(base * policy.threshold_ratio)
        retain = int(base * policy.retain_ratio)
    except (OverflowError, ValueError):
        return _rejected(("token arithmetic cannot be represented",))
    shadowed = trigger - retain - policy.fixed_overhead_tokens
    overhead = policy.safe_input_cap - (trigger + policy.fixed_overhead_tokens)
    headroom = policy.safe_input_cap - (trigger + policy.headroom_tokens)
    excess = shadowed - (
        policy.max_observed_summary_tokens + policy.safety_buffer_tokens
    )
    reasons = tuple(
        reason for failed, reason in (
            (excess < 0, "shadowed_tokens below summary plus safety buffer"),
            (overhead <= 0, "safe_margin_overhead must be positive"),
            (headroom <= 0, "safe_margin_headroom must be positive"),
        ) if failed
    )
    return CompactionMarginResult(
        base_tokens=base, trigger_tokens=trigger, retain_tokens=retain,
        shadowed_tokens=shadowed, safe_margin_overhead=overhead,
        safe_margin_headroom=headroom, excess_summary_headroom=excess,
        is_safe=not reasons, rejection_reasons=reasons,
    )


def validate_compaction_both_bases(
    policy: CompactionPolicyInput,
) -> tuple[CompactionMarginResult, CompactionMarginResult]:
    effective = evaluate_compaction_margin(policy)
    full = evaluate_compaction_margin(policy, use_effective_base=False)
    failures = tuple(
        f"{label}: {reason}"
        for label, result in (("W_eff", effective), ("W", full))
        for reason in result.rejection_reasons
    )
    if not effective.is_safe or not full.is_safe:
        raise ValueError("; ".join(failures))
    return effective, full
