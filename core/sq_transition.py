"""Чистый автомат скользящего карантина с декларативными эффектами."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from core.sq_episode_policy import (
    compute_quota_hold_until_s, compute_slide_bounds,
    expired_needs_mirror_refresh, is_probe_due, mirror_ttl_s,
)
from core.sq_types import (
    ConfigSnapshot, Effect, EffectKind, HealthState, Outcome, OutcomeSample, PairKey,
)
from core.sq_window import (
    _prune_samples, _record_outcome, _should_quarantine, incomplete_window_until,
)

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
    quarantine_started_at_s: float = 0.0
    quota_hold_until_s: float = 0.0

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
    record: PairHealthRecord, event: TransitionEvent,
    kinds: tuple[EffectKind, ...], config: ConfigSnapshot,
) -> tuple[Effect, ...]:
    """Создаёт намерения; зеркало получает TTL по политике эпизода."""
    if len(kinds) == 1 and kinds[0] is not EffectKind.MIRROR_CACHE_SET:
        return (Effect(kinds[0], record.pair, event.at_s, event.detail),)
    ttl = mirror_ttl_s(record.quarantine_until_s, event.at_s, config)
    return tuple(
        Effect(
            kind, record.pair, event.at_s, event.detail,
            ttl_s=ttl if kind is EffectKind.MIRROR_CACHE_SET else 0.0,
        )
        for kind in kinds
    )

def _noop(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Сохраняет запись без эффектов."""
    return record, ()

def _initial_incomplete_until(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> float:
    """Open a fresh incomplete window whenever pre-event history is missing/stale."""
    if record.state is not HealthState.LIVE:
        return record.window_incomplete_until_s
    if config.window_s <= 0.0:
        return 0.0
    if (
        not math.isfinite(event.at_s)
        or event.at_s < 0.0
        or not (event.at_s - config.window_s < event.at_s)
    ):
        return record.window_incomplete_until_s
    if record.window_incomplete_until_s > event.at_s:
        return record.window_incomplete_until_s
    if record.window_incomplete_until_s > 0.0 and record.window_incomplete_until_s == event.at_s:
        return 0.0
    cutoff = event.at_s - config.window_s
    if any(cutoff < s.at_s <= event.at_s for s in record.samples):
        return 0.0
    return incomplete_window_until(event.at_s, config)

def _observe(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> PairHealthRecord:
    """Collect only traffic evidence, preserving the cross-window streak."""
    outcome = (
        Outcome.SUCCESS if event.kind is EventKind.TRAFFIC_SUCCESS
        else event.outcome or Outcome.FAIL_OTHER
    )
    win = _record_outcome(
        record.samples, record.consecutive_failures,
        _initial_incomplete_until(record, event, config),
        outcome, event.at_s, config,
    )
    return replace(
        record, consecutive_failures=win.consecutive_failures, last_outcome=outcome,
        last_detail=event.detail, samples=win.samples,
        window_incomplete_until_s=win.window_incomplete_until_s,
    )

def _slide(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot,
    *, new_episode: bool = False,
) -> TransitionResult:
    """Продлевает карантин до потолка; терминальный отказ не сдвигает срок."""
    if event.outcome is Outcome.FAIL_TERMINAL:
        updated = replace(record, last_outcome=Outcome.FAIL_TERMINAL, last_detail=event.detail)
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,), config)
    started_at, until = compute_slide_bounds(
        record, event.at_s, event.retry_after_s, config,
        new_episode=new_episode, outcome=event.outcome,
    )
    quota_hold_until_s = compute_quota_hold_until_s(
        record.quota_hold_until_s, started_at, event.at_s,
        event.retry_after_s, event.outcome, config,
    )
    updated = replace(
        record, quarantine_until_s=until, quarantine_started_at_s=started_at,
        quota_hold_until_s=quota_hold_until_s,
        last_outcome=event.outcome or record.last_outcome, last_detail=event.detail,
    )
    return updated, _effects(
        updated, event, (EffectKind.PERSIST_CHECKPOINT, EffectKind.MIRROR_CACHE_SET), config
    )

def _traffic(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Evaluate complete-window rates or the sparse failure-streak fallback."""
    if event.kind is EventKind.TRAFFIC_FAILURE and event.outcome is Outcome.FAIL_TERMINAL:
        updated = replace(
            record, last_outcome=Outcome.FAIL_TERMINAL, last_detail=event.detail,
            window_incomplete_until_s=_initial_incomplete_until(record, event, config),
        )
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,), config)
    updated = _observe(record, event, config)
    if record.state is not HealthState.LIVE:
        if event.kind is EventKind.TRAFFIC_SUCCESS:
            return _reset(updated, event, config)
        return _slide(updated, event, config)
    if event.kind is EventKind.TRAFFIC_SUCCESS:
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,), config)
    samples = updated.samples
    if not event.at_s - config.window_s < event.at_s:
        samples = _prune_samples(samples, event.at_s, config)
    if not _should_quarantine(
        samples, updated.consecutive_failures, updated.window_incomplete_until_s, config
    ):
        return updated, _effects(updated, event, (EffectKind.PERSIST_CHECKPOINT,), config)
    quarantined, effects = _slide(
        replace(updated, state=HealthState.QUARANTINED), event, config, new_episode=True
    )
    return quarantined, effects + _effects(quarantined, event, (EffectKind.EMIT_METRIC,), config)

def _expired(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Сохраняет карантин после истечения TTL и один раз обновляет зеркало."""
    if not expired_needs_mirror_refresh(record, event.at_s):
        return record, ()
    updated = replace(record, last_detail="quarantine_expired")
    return updated, _effects(
        updated, event, (EffectKind.PERSIST_CHECKPOINT, EffectKind.MIRROR_CACHE_SET), config
    )

def _probe_due(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Запрашивает пробу при наступлении окна по политике эпизода."""
    if is_probe_due(record, event.at_s, config, quota_hold_until_s=record.quota_hold_until_s):
        return record, _effects(record, event, (EffectKind.SCHEDULE_PROBE,), config)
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
        updated = replace(record, last_outcome=event.outcome, last_detail=event.detail)
        return _reset(updated, event, config)
    if event.outcome is Outcome.FAIL_TERMINAL:
        updated = replace(
            record, state=HealthState.QUARANTINED,
            last_outcome=Outcome.FAIL_TERMINAL, last_detail=event.detail,
        )
        kinds: tuple[EffectKind, ...] = (EffectKind.PERSIST_CHECKPOINT,)
        if record.state is HealthState.PROBING:
            kinds += (EffectKind.EMIT_METRIC,)
        return updated, _effects(updated, event, kinds, config)
    updated, effects = _slide(replace(record, state=HealthState.QUARANTINED), event, config)
    if record.state is HealthState.PROBING:
        effects += _effects(updated, event, (EffectKind.EMIT_METRIC,), config)
    return updated, effects

def _reset(
    record: PairHealthRecord, event: TransitionEvent, config: ConfigSnapshot
) -> TransitionResult:
    """Снимает карантин; отключение и сброс меняют эпоху ровно на единицу."""
    epoch_inc = int(event.kind in (EventKind.CONFIG_OFF, EventKind.EPOCH_RESET))
    updated = replace(
        record, state=HealthState.LIVE, consecutive_failures=0, quarantine_until_s=0.0,
        quarantine_started_at_s=0.0, quota_hold_until_s=0.0, last_probe_at_s=0.0,
        epoch=record.epoch + epoch_inc, samples=(),
        window_incomplete_until_s=incomplete_window_until(event.at_s, config),
        recovery_generation=record.recovery_generation + 1,
    )
    kinds: tuple[EffectKind, ...] = (EffectKind.PERSIST_CHECKPOINT,)
    if record.state is not HealthState.LIVE:
        kinds += (EffectKind.MIRROR_CACHE_CLEAR, EffectKind.EMIT_METRIC)
    return updated, _effects(updated, event, kinds, config)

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
    return replace(updated, version=record.version + 1), effects
