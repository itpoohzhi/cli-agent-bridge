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

    Samples are stored in observation order; capacity keeps the newest suffix.
    Explicit incompleteness expires by time; pruning never resets the streak.
    """
    incomplete_until = state.window_incomplete_until_s
    if not state.samples:
        if at_s >= incomplete_until:
            incomplete_until = 0.0
        if incomplete_until == state.window_incomplete_until_s:
            return state
        return WindowState((), state.consecutive_failures, incomplete_until)
    retained = _prune_samples(state.samples, at_s, config)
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
    return _record_outcome(
        state.samples, state.consecutive_failures, state.window_incomplete_until_s,
        outcome, at_s, config,
    )


def _prune_samples(
    samples: tuple[OutcomeSample, ...], at_s: float, config: ConfigSnapshot
) -> tuple[OutcomeSample, ...]:
    """Reuse valid tuples; filter arbitrary observation order before capacity."""
    cutoff = at_s - config.window_s
    for index, sample in enumerate(samples):
        if not cutoff < sample.at_s <= at_s:
            retained = list(samples[:index])
            for candidate in samples[index + 1:]:
                if cutoff < candidate.at_s <= at_s:
                    retained.append(candidate)
            samples = tuple(retained)
            break
    overflow = len(samples) - config.max_window_samples
    return samples[overflow:] if overflow > 0 else samples


def _record_outcome(
    samples: tuple[OutcomeSample, ...], consecutive_failures: int,
    incomplete_until: float, outcome: Outcome, at_s: float, config: ConfigSnapshot,
) -> WindowState:
    """Collect traffic without allocating an input WindowState wrapper."""
    samples = _prune_samples(samples, at_s, config) if samples else ()
    if at_s >= incomplete_until:
        incomplete_until = 0.0
    samples += (OutcomeSample(at_s, outcome),)
    if len(samples) > config.max_window_samples:
        # Preserve pruning semantics even for non-positive/non-finite windows.
        samples = _prune_samples(samples, at_s, config)
    return WindowState(
        samples, 0 if outcome is Outcome.SUCCESS else consecutive_failures + 1,
        incomplete_until,
    )


def incomplete_window_until(at_s: float, config: ConfigSnapshot) -> float:
    """Return the expiry timestamp for a newly started incomplete window."""
    return at_s + config.window_s


def should_quarantine(state: WindowState, at_s: float, config: ConfigSnapshot) -> bool:
    """Evaluate strict failure rate, or the sparse cross-window streak fallback.

    Capacity saturation evaluates the retained suffix. Explicit incompleteness
    blocks only the rate branch. Enablement is applied by the runtime.
    """
    current = prune_window(state, at_s, config)
    return _should_quarantine(
        current.samples, current.consecutive_failures,
        current.window_incomplete_until_s, config,
    )


def _should_quarantine(
    samples: tuple[OutcomeSample, ...], consecutive_failures: int,
    incomplete_until: float, config: ConfigSnapshot,
) -> bool:
    """Evaluate already pruned evidence without another scan or wrapper."""
    count = len(samples)
    if count < config.min_samples or incomplete_until > 0.0:
        return consecutive_failures >= config.failure_threshold
    failures = 0
    success = Outcome.SUCCESS
    for sample in samples:
        if sample.outcome is not success:
            failures += 1
    return failures / count > config.error_rate_threshold
