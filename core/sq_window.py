"""Pure bounded traffic history; callers supply time and own all state/effects."""

from dataclasses import dataclass

from core.sq_types import ConfigSnapshot, Outcome, OutcomeSample


@dataclass(frozen=True, slots=True)
class WindowState:
    """Immutable window evidence and the failure streak spanning expired windows."""

    samples: tuple[OutcomeSample, ...] = ()
    consecutive_failures: int = 0
    window_incomplete_until_s: float = 0.0


def prune_window(
    state: WindowState, at_s: float, config: ConfigSnapshot
) -> WindowState:
    """Retain (at_s - window_s, at_s], then bound capacity, including on shrink.

    Samples are stored in observation order. Dropped unexpired evidence prevents
    rate decisions until its natural expiry; pruning never resets the streak.
    """
    incomplete_until = state.window_incomplete_until_s
    if not state.samples:
        if at_s >= incomplete_until:
            incomplete_until = 0.0
        if incomplete_until == state.window_incomplete_until_s:
            return state
        return WindowState((), state.consecutive_failures, incomplete_until)
    cutoff = at_s - config.window_s
    retained = tuple(
        sample
        for sample in state.samples
        if cutoff < sample.at_s <= at_s
    )
    overflow = max(0, len(retained) - config.max_window_samples)
    if overflow:
        for dropped in retained[:overflow]:
            incomplete_until = max(incomplete_until, dropped.at_s + config.window_s)
        retained = retained[overflow:]
    if at_s >= incomplete_until:
        incomplete_until = 0.0
    if retained == state.samples and incomplete_until == state.window_incomplete_until_s:
        return state
    return WindowState(retained, state.consecutive_failures, incomplete_until)


def record_outcome(
    state: WindowState, outcome: Outcome, at_s: float, config: ConfigSnapshot
) -> WindowState:
    """Insert one eligible traffic outcome; probes/admission refusals stay outside.

    A success resets only the streak. Even incomplete windows collect outcomes.
    Time is supplied in the same time domain as the existing sample timestamps.
    """
    current = prune_window(state, at_s, config)
    updated = WindowState(
        (*current.samples, OutcomeSample(at_s, outcome)),
        (
            0 if outcome is Outcome.SUCCESS else current.consecutive_failures + 1
        ),
        current.window_incomplete_until_s,
    )
    if at_s - config.window_s < at_s and len(updated.samples) <= config.max_window_samples:
        return updated
    return prune_window(updated, at_s, config)


def should_quarantine(state: WindowState, at_s: float, config: ConfigSnapshot) -> bool:
    """Evaluate strict failure rate, or the sparse cross-window streak fallback.

    Capacity saturation disables the rate branch, never enabling the fallback
    at or above min_samples. Enablement is applied by the runtime, not this rule.
    """
    current = prune_window(state, at_s, config)
    count = len(current.samples)
    if count < config.min_samples:
        return current.consecutive_failures >= config.failure_threshold
    if current.window_incomplete_until_s != 0.0:
        return False
    failures = sum(sample.outcome is not Outcome.SUCCESS for sample in current.samples)
    return failures / count > config.error_rate_threshold
