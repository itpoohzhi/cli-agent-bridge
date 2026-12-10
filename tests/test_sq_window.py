"""VER-001/003: traffic-window decisions independent of runtime effects."""

from __future__ import annotations

import os
import tempfile
from dataclasses import replace

import pytest
from sq_test_support import (
    guard_shared_cache,
    FakeClock,
    SqPaths,
    sq_clock as sq_clock,
    sq_isolation as sq_isolation,
)

from core.sq_policy import validate_policy_config
from core.sq_types import ConfigSnapshot, Outcome, OutcomeSample
from core.sq_window import WindowState, prune_window, record_outcome, should_quarantine

pytestmark = pytest.mark.usefixtures("sq_isolation")
SUCCESS, FAILURE = Outcome.SUCCESS, Outcome.FAIL_503


def collect(
    outcomes: list[Outcome], config: ConfigSnapshot, at_s: float = 100.0
) -> WindowState:
    state = WindowState()
    for outcome in outcomes:
        state = record_outcome(state, outcome, at_s, config)
    return state


def test_exact_defaults() -> None:
    """VER-001: public snapshots and validated defaults agree with the spec."""
    for config in (ConfigSnapshot(), validate_policy_config()):
        assert (config.window_s, config.error_rate_threshold) == (300.0, 0.25)
        assert (config.min_samples, config.failure_threshold) == (4, 5)
        assert config.max_window_samples == 512


@pytest.mark.parametrize(
    ("outcomes", "quarantined"),
    [
        ([FAILURE, SUCCESS, SUCCESS, SUCCESS], False),
        ([FAILURE, SUCCESS, FAILURE, SUCCESS], True),
        ([SUCCESS, SUCCESS, FAILURE, SUCCESS], False),
    ],
)
def test_strict_rate_boundary(outcomes: list[Outcome], quarantined: bool) -> None:
    """VER-001: exactly 25% stays LIVE; above 25% becomes QUARANTINED."""
    config = validate_policy_config()
    state = collect(outcomes, config)
    assert len(state.samples) == 4
    assert should_quarantine(state, 100.0, config) is quarantined


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_minimum_sample_boundary(count: int) -> None:
    """VER-001: 1–3 errors cannot trigger rate quarantine; four can."""
    config = validate_policy_config()
    state = collect([FAILURE] * count, config)
    assert should_quarantine(state, 100.0, config) is (count == 4)


@pytest.mark.parametrize(
    ("elapsed", "retained"), [(299.999, 4), (300.0, 0), (300.001, 0)]
)
def test_half_open_window(sq_clock: FakeClock, elapsed: float, retained: int) -> None:
    """VER-001: errors at the left boundary are excluded from (t−300, t]."""
    config = validate_policy_config()
    state = collect([FAILURE] * 4, config, sq_clock())
    sq_clock.advance(elapsed)
    pruned = prune_window(state, sq_clock(), config)
    assert len(pruned.samples) == retained
    assert pruned.consecutive_failures == 4
    assert should_quarantine(state, sq_clock(), config) is (retained == 4)
    updated = record_outcome(state, SUCCESS, sq_clock(), config)
    assert updated.samples[-1] == OutcomeSample(sq_clock(), SUCCESS)


def test_expired_errors_do_not_bias_new_window() -> None:
    """VER-001: stale errors leave the denominator and numerator together."""
    config = validate_policy_config()
    state = collect([FAILURE] * 3, config, 100.0)
    for outcome in [SUCCESS, FAILURE, SUCCESS, SUCCESS]:
        state = record_outcome(state, outcome, 400.0, config)
    assert len(state.samples) == 4
    assert sum(sample.outcome is not SUCCESS for sample in state.samples) == 1
    assert not should_quarantine(state, 400.0, config)


def test_sparse_failures_keep_streak(sq_clock: FakeClock) -> None:
    """VER-001: expiry never resets the five-failure cross-window fallback."""
    config = validate_policy_config()
    state = WindowState()
    for count in range(1, 6):
        state = record_outcome(state, FAILURE, sq_clock(), config)
        assert len(state.samples) == 1
        assert state.consecutive_failures == count
        assert should_quarantine(state, sq_clock(), config) is (count == 5)
        sq_clock.advance(301.0)
        state = prune_window(state, sq_clock(), config)
        assert state.samples == ()
        assert state.consecutive_failures == count


def test_success_resets_streak_preserving_observations() -> None:
    """VER-001: success resets fallback, while valid errors still affect rate."""
    config = validate_policy_config()
    state = collect([FAILURE] * 3, config)
    state = record_outcome(state, SUCCESS, 101.0, config)
    assert state.consecutive_failures == 0
    assert tuple(sample.outcome for sample in state.samples) == (FAILURE,) * 3 + (
        SUCCESS,
    )
    assert should_quarantine(state, 101.0, config)
    state = record_outcome(state, FAILURE, 402.0, config)
    assert state.consecutive_failures == 1
    assert not should_quarantine(state, 402.0, config)


@pytest.mark.parametrize(
    "failure", [outcome for outcome in Outcome if outcome is not SUCCESS]
)
def test_all_accepted_failure_classes(failure: Outcome) -> None:
    """VER-001: all FAIL_* traffic contributes to the same failure numerator."""
    config = validate_policy_config()
    state = collect([SUCCESS, failure, SUCCESS, failure], config)
    assert should_quarantine(state, 100.0, config)


def test_prune_before_capacity() -> None:
    """VER-003: dropping expired evidence must not mark the window incomplete."""
    config = replace(validate_policy_config(), max_window_samples=4)
    state = collect([SUCCESS] * 4, config, 100.0)
    state = record_outcome(state, FAILURE, 400.0, config)
    assert state.samples == (OutcomeSample(400.0, FAILURE),)
    assert state.window_incomplete_until_s == 0.0


@pytest.mark.parametrize(("capacity", "interval", "count"), [(4, 1.0, 600), (512, 0.5, 1200)])
def test_sustained_capacity_overflow_quarantines(
    capacity: int, interval: float, count: int,
) -> None:
    """F-001: retained evidence still triggers the rate rule after saturation."""
    config = validate_policy_config({"max_window_samples": capacity})
    state = WindowState()
    quarantined_after_overflow = False
    for index in range(count):
        at_s = index * interval
        state = record_outcome(state, FAILURE if index % 2 else SUCCESS, at_s, config)
        verdict = should_quarantine(state, at_s, config)
        if index >= capacity:
            quarantined_after_overflow |= verdict
            assert verdict  # Alternating suffixes stay above 25% throughout overflow.
        assert len(state.samples) <= capacity
        assert state.window_incomplete_until_s == 0.0
    assert quarantined_after_overflow


def test_incomplete_window_still_allows_sparse_fallback() -> None:
    """VER-003: incomplete rate evidence does not block fallback below min_samples."""
    config = replace(validate_policy_config(), max_window_samples=4)
    state = collect([SUCCESS] * 4, config, 100.0)
    for at_s in (101.0, 102.0, 103.0, 104.0, 105.0):
        state = record_outcome(state, FAILURE, at_s, config)
    state = replace(state, window_incomplete_until_s=401.0)
    config = replace(config, min_samples=5, max_window_samples=5)
    assert len(state.samples) == 4
    assert state.window_incomplete_until_s > 106.0
    assert should_quarantine(state, 106.0, config)


def test_configured_shrink_and_pair_independence() -> None:
    """VER-003: shrinking bounds history without disabling rate or mutating other pairs."""
    config = validate_policy_config()
    healthy = collect([SUCCESS] * 8, config)
    failing = collect([FAILURE] * 8, config)
    shrunk = prune_window(failing, 101.0, replace(config, max_window_samples=4))
    assert len(shrunk.samples) == 4
    assert shrunk.window_incomplete_until_s == 0.0
    assert should_quarantine(shrunk, 101.0, replace(config, max_window_samples=4))
    assert shrunk.consecutive_failures == 8
    assert len(failing.samples) == len(healthy.samples) == 8
    assert not should_quarantine(healthy, 101.0, config)
    assert should_quarantine(failing, 101.0, config)


@pytest.mark.parametrize(
    "operation",
    ["open", "path", "os_open", "replace", "rename", "dir_fd", "tempfile", "fd"],
)
@pytest.mark.parametrize("alias", [False, True])
def test_shared_cache_guard(
    sq_isolation: SqPaths,
    operation: str,
    alias: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VER-010: the guard rejects direct/aliased writes before production I/O."""
    protected = sq_isolation.quota_cache.with_name("protected-cache.json")
    protected.write_text("original", encoding="utf-8")
    target = protected
    if alias:
        target = sq_isolation.quota_cache.with_name("cache-alias")
        target.symlink_to(protected)
    source = sq_isolation.quota_cache.with_name("publication.tmp")
    source.write_text("isolated", encoding="utf-8")
    fd = os.open(protected, os.O_WRONLY) if operation == "fd" else None
    guard_shared_cache(monkeypatch, protected)
    with pytest.raises(AssertionError, match="shared-cache write forbidden"):
        if operation == "open":
            with open(target, "a", encoding="utf-8"):
                pass
        elif operation == "path":
            target.write_bytes(b"blocked")
        elif operation == "os_open":
            os.close(os.open(target, os.O_CREAT | os.O_WRONLY, 0o600))
        elif operation == "replace":
            os.replace(source, target)
        elif operation == "rename":
            source.rename(target)
        elif operation == "tempfile":
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=target.name, suffix=".tmp"
            ) as handle:
                os.replace(handle.name, target)
        elif operation == "fd":
            assert fd is not None
            try:
                with open(fd, "w", closefd=False):
                    pass
            finally:
                os.close(fd)
        else:
            fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.replace(source, target.name, dst_dir_fd=fd)
            finally:
                os.close(fd)
    assert source.read_text(encoding="utf-8") == "isolated"
    assert protected.read_text(encoding="utf-8") == "original"
