"""Регрессии арифметики и строгих границ компакции."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from core.compaction_margin import (
    CompactionPolicyInput,
    evaluate_compaction_margin,
    validate_compaction_both_bases,
)


def _policy() -> CompactionPolicyInput:
    return CompactionPolicyInput(
        context_window=1048576, headroom_tokens=65536,
        threshold_ratio=0.50, retain_ratio=0.15,
        fixed_overhead_tokens=56000, safe_input_cap=800000,
        max_observed_summary_tokens=4877, safety_buffer_tokens=8192,
    )


def test_reference_margins_on_both_bases() -> None:
    effective, full = validate_compaction_both_bases(_policy())
    assert effective.base_tokens == 983040
    assert effective.trigger_tokens == 491520
    assert effective.retain_tokens == 147456
    assert effective.shadowed_tokens == 288064
    assert effective.safe_margin_overhead == 252480
    assert effective.safe_margin_headroom == 242944
    assert effective.excess_summary_headroom == 274995
    assert effective.is_safe and effective.rejection_reasons == ()
    assert full.base_tokens == 1048576
    assert full.trigger_tokens == 524288
    assert full.retain_tokens == 157286
    assert full.shadowed_tokens == 311002
    assert full.safe_margin_overhead == 219712
    assert full.safe_margin_headroom == 210176
    assert full.excess_summary_headroom == 297933
    assert full.is_safe and full.rejection_reasons == ()


def test_broken_low_threshold_is_rejected() -> None:
    policy = replace(_policy(), threshold_ratio=0.16, retain_ratio=0.10)
    result = evaluate_compaction_margin(policy)
    assert result.trigger_tokens == 157286
    assert result.retain_tokens == 98304
    assert result.shadowed_tokens == 2982
    assert result.excess_summary_headroom == -10087
    assert not result.is_safe
    assert result.rejection_reasons == (
        "shadowed_tokens below summary plus safety buffer",
    )
    with pytest.raises(ValueError, match="W_eff:.*shadowed"):
        validate_compaction_both_bases(policy)


def test_high_threshold_exceeds_safe_cap() -> None:
    policy = replace(_policy(), threshold_ratio=0.80)
    result = evaluate_compaction_margin(policy)
    assert result.trigger_tokens == 786432
    assert result.safe_margin_overhead == -42432
    assert result.safe_margin_headroom == -51968
    assert not result.is_safe
    assert len(result.rejection_reasons) == 2
    with pytest.raises(ValueError, match="safe_margin"):
        validate_compaction_both_bases(policy)


@pytest.mark.parametrize(
    ("threshold", "retain"),
    [(0.15, 0.15), (0.10, 0.15), (-0.5, 0.1), (0.5, -0.1),
     (0.0, 0.1), (1.0, 0.1), (0.5, 0.0), (0.5, float("nan")),
     (float("inf"), 0.1), (0.5, True)],
)
def test_invalid_ratios_fail_closed(threshold: float, retain: float) -> None:
    policy = replace(_policy(), threshold_ratio=threshold, retain_ratio=retain)
    assert not evaluate_compaction_margin(policy).is_safe
    with pytest.raises(ValueError):
        validate_compaction_both_bases(policy)


@pytest.mark.parametrize(
    "field",
    ["context_window", "headroom_tokens", "fixed_overhead_tokens",
     "safe_input_cap", "max_observed_summary_tokens", "safety_buffer_tokens"],
)
@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_invalid_budgets_fail_closed(field: str, value: object) -> None:
    policy = replace(_policy(), **{field: value})
    result = evaluate_compaction_margin(policy)
    assert not result.is_safe
    assert field in "; ".join(result.rejection_reasons)
    with pytest.raises(ValueError):
        validate_compaction_both_bases(policy)


@pytest.mark.parametrize("headroom", [1048576, 1048577])
def test_headroom_must_leave_positive_effective_window(headroom: int) -> None:
    policy = replace(_policy(), headroom_tokens=headroom)
    for effective in (True, False):
        assert not evaluate_compaction_margin(
            policy, use_effective_base=effective,
        ).is_safe


def test_validator_checks_full_base_independently() -> None:
    policy = replace(_policy(), safe_input_cap=580000)
    assert evaluate_compaction_margin(policy).is_safe
    full = evaluate_compaction_margin(policy, use_effective_base=False)
    assert full.safe_margin_overhead == -288
    assert full.safe_margin_headroom == -9824
    assert not full.is_safe
    with pytest.raises(ValueError, match="W: safe_margin"):
        validate_compaction_both_bases(policy)


def _boundary_policy() -> CompactionPolicyInput:
    return CompactionPolicyInput(
        context_window=1000, headroom_tokens=100,
        threshold_ratio=0.5, retain_ratio=0.1,
        fixed_overhead_tokens=100, safe_input_cap=700,
        max_observed_summary_tokens=200, safety_buffer_tokens=60,
    )


def test_summary_equality_is_safe_but_one_token_excess_is_not() -> None:
    policy = _boundary_policy()
    result = evaluate_compaction_margin(policy)
    assert result.shadowed_tokens == 260
    assert result.excess_summary_headroom == 0
    assert result.is_safe
    for field in ("max_observed_summary_tokens", "safety_buffer_tokens"):
        changed = replace(policy, **{field: getattr(policy, field) + 1})
        rejected = evaluate_compaction_margin(changed)
        assert rejected.excess_summary_headroom == -1
        assert not rejected.is_safe
        with pytest.raises(ValueError, match="W_eff:"):
            validate_compaction_both_bases(changed)


@pytest.mark.parametrize("overhead", [50, 200])
def test_safe_cap_margins_require_strict_positivity(overhead: int) -> None:
    policy = replace(
        _boundary_policy(), fixed_overhead_tokens=overhead,
        max_observed_summary_tokens=1, safety_buffer_tokens=1,
    )
    cap = 450 + max(overhead, policy.headroom_tokens)
    equality = evaluate_compaction_margin(replace(policy, safe_input_cap=cap))
    assert min(equality.safe_margin_overhead, equality.safe_margin_headroom) == 0
    assert not equality.is_safe
    positive = evaluate_compaction_margin(replace(policy, safe_input_cap=cap + 1))
    assert min(positive.safe_margin_overhead, positive.safe_margin_headroom) == 1
    assert positive.is_safe
    negative = evaluate_compaction_margin(replace(policy, safe_input_cap=cap - 1))
    assert min(negative.safe_margin_overhead, negative.safe_margin_headroom) == -1
    assert not negative.is_safe


def test_policy_and_result_are_frozen() -> None:
    policy = _policy()
    result = evaluate_compaction_margin(policy)
    with pytest.raises(FrozenInstanceError):
        setattr(policy, "context_window", 1)
    with pytest.raises(FrozenInstanceError):
        setattr(result, "is_safe", False)
