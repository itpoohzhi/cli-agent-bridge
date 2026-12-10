"""Чистый автомат скользящего карантина с декларативными эффектами."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from core.sq_types import (
    ConfigSnapshot,
    Effect,
    EffectKind,
    HealthState,
    Outcome,
    OutcomeSample,
    PairKey,
)
from core.sq_window import _record_outcome, _should_quarantine, _prune_samples


@dataclass(frozen=True, slots=True)
class PairHealthRecord:
    """Неизменяемое состояние здоровья пары в конкретной эпохе."""

    pair: PairKey
    state: HealthState = HealthState.LIVE
    consecutive_failures: int = 0
    quarantine_until_s: float = 0.0
    last_probe_at_s: float = 0.0
    epoch: int = 0
    version: int = 0
    last_outcome: Outcome | None = None
    last_detail: str = ""
    samples: tuple[OutcomeSample, ...] = ()
    window_incomplete_until_s: float = 0.0
    recovery_generation: int = 0


class EventKind(str, Enum):
    """Полный набор событий автомата."""

    TRAFFIC_SUCCESS = "TRAFFIC_SUCCESS"
    TRAFFIC_FAILURE = "TRAFFIC_FAILURE"
    QUARANTINE_EXPIRED = "QUARANTINE_EXPIRED"
    PROBE_DUE = "PROBE_DUE"
    PROBE_LEASE_ACQUIRED = "PROBE_LEASE_ACQUIRED"
    PROBE_RESULT = "PROBE_RESULT"
    MANUAL_UNBAN = "MANUAL_UNBAN"
    CONFIG_OFF = "CONFIG_OFF"
    EPOCH_RESET = "EPOCH_RESET"


@dataclass(frozen=True, slots=True)
class TransitionEvent:
    """Событие с временем и необязательной защитой от устаревшей эпохи."""

    kind: EventKind
    at_s: float
    epoch: int | None = None
    outcome: Outcome | None = None
    retry_after_s: float | None = None
    detail: str = ""
    recovery_generation: int | None = None


TransitionResult = tuple[PairHealthRecord, tuple[Effect, ...]]
Handler = Callable[[PairHealthRecord, TransitionEvent, ConfigSnapshot], TransitionResult]


def _effects(
    record: PairHealthRecord, event: TransitionEvent, kinds: tuple[EffectKind, ...]
) -> tuple[Effect, ...]:
    """Создаёт намерения; зеркало получает оставшийся срок карантина."""
    if len(kinds) == 1 and kinds[0] is not EffectKind.MIRROR_CACHE_SET:
        return (Effect(kinds[0], record.pair, event.at_s, event.detail),)
    return tuple(
        Effect(
            kind=kind,
            pair=record.pair,
            at_s=event.at_s,
            detail=event.detail,
            ttl_s=max(0.0, record.quarantine_until_s - event.at_s)
            if kind is EffectKind.MIRROR_CACHE_SET
            else 0.0,
        )
        for kind in kinds
    )


def _noop(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Сохраняет запись без эффектов."""
    return record, ()


def _observe(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> PairHealthRecord:
    """Collect only traffic evidence, preserving the cross-window streak."""
    outcome = (
        Outcome.SUCCESS
        if event.kind is EventKind.TRAFFIC_SUCCESS
        else event.outcome or Outcome.FAIL_OTHER
    )
    window = _record_outcome(
        record.samples, record.consecutive_failures, record.window_incomplete_until_s,
        outcome,
        event.at_s,
        config,
    )
    return PairHealthRecord(
        record.pair, record.state, window.consecutive_failures, record.quarantine_until_s,
        record.last_probe_at_s, record.epoch, record.version, outcome, event.detail,
        window.samples, window.window_incomplete_until_s, record.recovery_generation,
    )


def _slide(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Продлевает карантин без сокращения уже установленного срока."""
    updated = PairHealthRecord(
        record.pair, record.state, record.consecutive_failures,
        max(record.quarantine_until_s, event.at_s + max(config.quarantine_ttl_s, event.retry_after_s or 0.0)),
        record.last_probe_at_s, record.epoch, record.version, event.outcome or record.last_outcome,
        event.detail, record.samples, record.window_incomplete_until_s, record.recovery_generation,
    )
    return updated, _effects(
        updated,
        event,
        (
            EffectKind.PERSIST_CHECKPOINT,
            EffectKind.MIRROR_CACHE_SET,
        ),
    )


def _traffic(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Evaluate complete-window rates or the sparse failure-streak fallback."""
    updated = _observe(record, event, config)
    if record.state is not HealthState.LIVE:
        if event.kind is EventKind.TRAFFIC_FAILURE:
            return _slide(updated, event, config)
        if record.state is HealthState.QUARANTINED and event.at_s >= record.quarantine_until_s:
            return _reset(updated, event, config)
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,))
    samples = updated.samples  # Prior evidence is pruned; check the new sample's range.
    if not event.at_s - config.window_s < event.at_s:
        samples = _prune_samples(samples, event.at_s, config)
    if not _should_quarantine(
        samples, updated.consecutive_failures,
        updated.window_incomplete_until_s, config,
    ):
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,))
    updated, effects = _slide(
        PairHealthRecord(
            updated.pair, HealthState.QUARANTINED, updated.consecutive_failures,
            updated.quarantine_until_s, updated.last_probe_at_s, updated.epoch, updated.version,
            updated.last_outcome, updated.last_detail, updated.samples,
            updated.window_incomplete_until_s, updated.recovery_generation,
        ), event, config
    )
    return updated, effects + _effects(updated, event, (EffectKind.EMIT_METRIC,))


def _expired(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Queued work is not a physical lease; PROBING awaits bounded completion."""
    if event.at_s >= record.quarantine_until_s:
        return _reset(record, event, config)
    return record, ()


def _probe_due(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Запрашивает пробу при истечении карантина или интервала проверки."""
    if (
        event.at_s >= record.quarantine_until_s
        or event.at_s - record.last_probe_at_s >= config.probe_interval_s
    ):
        return record, _effects(record, event, (EffectKind.SCHEDULE_PROBE,))
    return record, ()


def _probe_lease(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Отмечает начало пробы после получения внешней аренды."""
    return PairHealthRecord(
        record.pair, HealthState.PROBING, record.consecutive_failures, record.quarantine_until_s,
        event.at_s, record.epoch, record.version, record.last_outcome, record.last_detail,
        record.samples, record.window_incomplete_until_s, record.recovery_generation,
    ), ()


def _probe_result(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Восстанавливает пару по успеху или возвращает неудачную пробу в карантин."""
    if event.outcome is None:
        return record, ()
    if event.outcome is Outcome.SUCCESS:
        return _reset(
            PairHealthRecord(
                record.pair, record.state, record.consecutive_failures, record.quarantine_until_s,
                record.last_probe_at_s, record.epoch, record.version, event.outcome, event.detail,
                record.samples, record.window_incomplete_until_s, record.recovery_generation,
            ),
            event,
            config,
        )
    updated, effects = _slide(
        PairHealthRecord(
            record.pair, HealthState.QUARANTINED, record.consecutive_failures,
            record.quarantine_until_s, record.last_probe_at_s, record.epoch, record.version,
            record.last_outcome, record.last_detail, record.samples,
            record.window_incomplete_until_s, record.recovery_generation,
        ), event, config
    )
    if record.state is HealthState.PROBING:
        effects += _effects(updated, event, (EffectKind.EMIT_METRIC,))
    return updated, effects


def _reset(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Снимает карантин; отключение и сброс меняют эпоху ровно на единицу."""
    updated = PairHealthRecord(
        record.pair, HealthState.LIVE, 0, 0.0, record.last_probe_at_s,
        record.epoch + int(event.kind in (EventKind.CONFIG_OFF, EventKind.EPOCH_RESET)),
        record.version, record.last_outcome, record.last_detail, (), 0.0,
        record.recovery_generation + 1,
    )
    kinds = (EffectKind.PERSIST_CHECKPOINT,)
    if record.state is not HealthState.LIVE:
        kinds += (EffectKind.MIRROR_CACHE_CLEAR, EffectKind.EMIT_METRIC)
    return updated, _effects(updated, event, kinds)


TRANSITION_TABLE: dict[tuple[HealthState, EventKind], Handler] = {
    (HealthState.LIVE, EventKind.TRAFFIC_SUCCESS): _traffic,
    (HealthState.LIVE, EventKind.TRAFFIC_FAILURE): _traffic,
    (HealthState.LIVE, EventKind.QUARANTINE_EXPIRED): _noop,
    (HealthState.QUARANTINED, EventKind.QUARANTINE_EXPIRED): _expired,
    (HealthState.PROBING, EventKind.QUARANTINE_EXPIRED): _noop,
    (HealthState.LIVE, EventKind.PROBE_DUE): _noop,
    (HealthState.LIVE, EventKind.PROBE_LEASE_ACQUIRED): _noop,
    (HealthState.LIVE, EventKind.PROBE_RESULT): _noop,
    (HealthState.LIVE, EventKind.MANUAL_UNBAN): _reset,
    (HealthState.LIVE, EventKind.CONFIG_OFF): _reset,
    (HealthState.LIVE, EventKind.EPOCH_RESET): _reset,
    (HealthState.QUARANTINED, EventKind.TRAFFIC_SUCCESS): _traffic,
    (HealthState.QUARANTINED, EventKind.TRAFFIC_FAILURE): _traffic,
    (HealthState.QUARANTINED, EventKind.PROBE_DUE): _probe_due,
    (HealthState.QUARANTINED, EventKind.PROBE_LEASE_ACQUIRED): _probe_lease,
    (HealthState.QUARANTINED, EventKind.PROBE_RESULT): _probe_result,
    (HealthState.QUARANTINED, EventKind.MANUAL_UNBAN): _reset,
    (HealthState.QUARANTINED, EventKind.CONFIG_OFF): _reset,
    (HealthState.QUARANTINED, EventKind.EPOCH_RESET): _reset,
    (HealthState.PROBING, EventKind.TRAFFIC_SUCCESS): _traffic,
    (HealthState.PROBING, EventKind.TRAFFIC_FAILURE): _traffic,
    (HealthState.PROBING, EventKind.PROBE_DUE): _noop,
    (HealthState.PROBING, EventKind.PROBE_LEASE_ACQUIRED): _noop,
    (HealthState.PROBING, EventKind.PROBE_RESULT): _probe_result,
    (HealthState.PROBING, EventKind.MANUAL_UNBAN): _reset,
    (HealthState.PROBING, EventKind.CONFIG_OFF): _reset,
    (HealthState.PROBING, EventKind.EPOCH_RESET): _reset,
}


def transition(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Применяет таблицу без мутаций, отбрасывая чужую эпоху до любых эффектов."""
    if event.epoch is not None and event.epoch != record.epoch:
        return record, ()
    generation = event.recovery_generation
    if event.kind in (EventKind.PROBE_RESULT, EventKind.PROBE_LEASE_ACQUIRED):
        generation = 0 if generation is None else generation
    if generation is not None and generation != record.recovery_generation:
        return record, ()
    updated, effects = TRANSITION_TABLE[record.state, event.kind](record, event, config)
    if updated is record or updated == record:
        return record, effects
    return PairHealthRecord(
        updated.pair, updated.state, updated.consecutive_failures, updated.quarantine_until_s,
        updated.last_probe_at_s, updated.epoch, record.version + 1, updated.last_outcome,
        updated.last_detail, updated.samples, updated.window_incomplete_until_s,
        updated.recovery_generation,
    ), effects
