"""Чистый автомат скользящего карантина с декларативными эффектами."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from core.sq_types import ConfigSnapshot, Effect, EffectKind, HealthState, Outcome, PairKey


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


class EventKind(str, Enum):
    """Полный набор событий автомата."""

    TRAFFIC_SUCCESS = "TRAFFIC_SUCCESS"
    TRAFFIC_FAILURE = "TRAFFIC_FAILURE"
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


TransitionResult = tuple[PairHealthRecord, tuple[Effect, ...]]
Handler = Callable[[PairHealthRecord, TransitionEvent, ConfigSnapshot], TransitionResult]


def _effects(
    record: PairHealthRecord, event: TransitionEvent, kinds: tuple[EffectKind, ...]
) -> tuple[Effect, ...]:
    """Создаёт намерения; зеркало получает оставшийся срок карантина."""
    return tuple(
        Effect(
            kind=kind, pair=record.pair, at_s=event.at_s, detail=event.detail,
            ttl_s=max(0.0, record.quarantine_until_s - event.at_s)
            if kind is EffectKind.MIRROR_CACHE_SET else 0.0,
        )
        for kind in kinds
    )


def _noop(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Сохраняет запись без эффектов."""
    return record, ()


def _traffic_success(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Сбрасывает серию ошибок в доступном состоянии."""
    if record.consecutive_failures == 0:
        return record, ()
    return replace(record, consecutive_failures=0,
                   last_outcome=Outcome.SUCCESS, last_detail=event.detail), ()


def _slide(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Продлевает карантин без сокращения уже установленного срока."""
    updated = replace(
        record,
        quarantine_until_s=max(
            record.quarantine_until_s,
            event.at_s + max(config.quarantine_ttl_s, event.retry_after_s or 0.0),
        ),
        last_outcome=event.outcome, last_detail=event.detail,
    )
    return updated, _effects(updated, event, (
        EffectKind.MIRROR_CACHE_SET, EffectKind.PERSIST_CHECKPOINT,
    ))


def _traffic_failure(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Накапливает ошибки и помещает пару в карантин на пороге."""
    updated = replace(record, consecutive_failures=record.consecutive_failures + 1,
                      last_outcome=event.outcome, last_detail=event.detail)
    if updated.consecutive_failures < config.failure_threshold:
        return updated, ()
    updated, effects = _slide(replace(updated, state=HealthState.QUARANTINED), event, config)
    return updated, effects + _effects(updated, event, (EffectKind.EMIT_METRIC,))


def _probe_due(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Запрашивает пробу при истечении карантина или интервала проверки."""
    if (event.at_s >= record.quarantine_until_s
            or event.at_s - record.last_probe_at_s >= config.probe_interval_s):
        return record, _effects(record, event, (EffectKind.SCHEDULE_PROBE,))
    return record, ()


def _probe_lease(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Отмечает начало пробы после получения внешней аренды."""
    return replace(record, state=HealthState.PROBING, last_probe_at_s=event.at_s), ()


def _probe_result(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Восстанавливает пару по успеху или возвращает неудачную пробу в карантин."""
    if event.outcome is None:
        return record, ()
    if event.outcome is Outcome.SUCCESS:
        updated = replace(record, state=HealthState.LIVE, consecutive_failures=0,
                          quarantine_until_s=0.0, last_outcome=event.outcome,
                          last_detail=event.detail)
        return updated, _effects(updated, event, (
            EffectKind.MIRROR_CACHE_CLEAR, EffectKind.PERSIST_CHECKPOINT,
            EffectKind.EMIT_METRIC,
        ))
    updated, effects = _slide(replace(record, state=HealthState.QUARANTINED), event, config)
    if record.state is HealthState.PROBING:
        effects += _effects(updated, event, (EffectKind.EMIT_METRIC,))
    return updated, effects


def _reset(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Снимает карантин; отключение и сброс меняют эпоху ровно на единицу."""
    updated = replace(
        record, state=HealthState.LIVE, consecutive_failures=0, quarantine_until_s=0.0,
        epoch=record.epoch + int(event.kind in (EventKind.CONFIG_OFF, EventKind.EPOCH_RESET)),
    )
    kinds = (EffectKind.PERSIST_CHECKPOINT,)
    if record.state is not HealthState.LIVE:
        kinds = (EffectKind.MIRROR_CACHE_CLEAR,) + kinds
    return updated, _effects(updated, event, kinds)


TRANSITION_TABLE: dict[tuple[HealthState, EventKind], Handler] = {
    (HealthState.LIVE, EventKind.TRAFFIC_SUCCESS): _traffic_success,
    (HealthState.LIVE, EventKind.TRAFFIC_FAILURE): _traffic_failure,
    (HealthState.LIVE, EventKind.PROBE_DUE): _noop,
    (HealthState.LIVE, EventKind.PROBE_LEASE_ACQUIRED): _noop,
    (HealthState.LIVE, EventKind.PROBE_RESULT): _noop,
    (HealthState.LIVE, EventKind.MANUAL_UNBAN): _reset,
    (HealthState.LIVE, EventKind.CONFIG_OFF): _reset,
    (HealthState.LIVE, EventKind.EPOCH_RESET): _reset,
    (HealthState.QUARANTINED, EventKind.TRAFFIC_SUCCESS): _noop,
    (HealthState.QUARANTINED, EventKind.TRAFFIC_FAILURE): _slide,
    (HealthState.QUARANTINED, EventKind.PROBE_DUE): _probe_due,
    (HealthState.QUARANTINED, EventKind.PROBE_LEASE_ACQUIRED): _probe_lease,
    (HealthState.QUARANTINED, EventKind.PROBE_RESULT): _probe_result,
    (HealthState.QUARANTINED, EventKind.MANUAL_UNBAN): _reset,
    (HealthState.QUARANTINED, EventKind.CONFIG_OFF): _reset,
    (HealthState.QUARANTINED, EventKind.EPOCH_RESET): _reset,
    (HealthState.PROBING, EventKind.TRAFFIC_SUCCESS): _noop,
    (HealthState.PROBING, EventKind.TRAFFIC_FAILURE): _slide,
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
    updated, effects = TRANSITION_TABLE[record.state, event.kind](record, event, config)
    if updated == record:
        return record, effects
    return replace(updated, version=record.version + 1), effects
