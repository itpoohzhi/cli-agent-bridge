"""Чистая политика скользящего эпизода карантина и сроков пересмотра."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Protocol

from core.drain_policy import MIN_RETRY_AFTER_S
from core.sq_types import ConfigSnapshot, HealthState, Outcome

class EpisodeRecord(Protocol):
    """Минимальный срез состояния пары для расчётов политики эпизода."""

    @property
    def state(self) -> HealthState:
        ...

    @property
    def quarantine_started_at_s(self) -> float:
        ...

    @property
    def quarantine_until_s(self) -> float:
        ...

    @property
    def last_probe_at_s(self) -> float:
        ...

    @property
    def last_detail(self) -> str:
        ...

def compute_slide_bounds(
    record: EpisodeRecord,
    at_s: float,
    retry_after_s: float | None,
    config: ConfigSnapshot,
    *,
    new_episode: bool = False,
    outcome: Outcome | None = None,
) -> tuple[float, float]:
    """Вычисляет начало эпизода и срок карантина с учётом потолка."""
    _ = outcome
    continuing = not new_episode and record.state is not HealthState.LIVE
    started_at = record.quarantine_started_at_s if continuing else at_s
    base_until = record.quarantine_until_s if continuing else 0.0
    proposed = at_s + max(config.quarantine_ttl_s, retry_after_s or 0.0)
    ceiling_until = started_at + config.quarantine_ceiling_s
    until = min(max(base_until, proposed), ceiling_until)
    return started_at, until

def compute_quota_hold_until_s(
    existing_hold_until_s: float,
    started_at_s: float,
    at_s: float,
    retry_after_s: float | None,
    outcome: Outcome | None,
    config: ConfigSnapshot,
) -> float:
    """Вычисляет монотонный срок удержания по сигналу квоты 429."""
    if (
        outcome is Outcome.FAIL_429
        and config.respect_quota_signal
        and retry_after_s is not None
        and retry_after_s > 0.0
    ):
        ceiling = started_at_s + config.quota_ceiling_max_s
        return max(existing_hold_until_s, min(at_s + retry_after_s, ceiling))
    return existing_hold_until_s

def mirror_ttl_s(
    until_s: float,
    at_s: float,
    config: ConfigSnapshot,
) -> float:
    """Возвращает TTL зеркала, не давая ему исчезнуть раньше следующей пробы."""
    return max(
        max(0.0, until_s - at_s),
        config.probe_interval_s,
        config.quarantine_ttl_s,
        float(MIN_RETRY_AFTER_S),
    )

def expired_needs_mirror_refresh(record: EpisodeRecord, at_s: float) -> bool:
    """Проверяет, нужно ли однократно обновить зеркало после истечения TTL."""
    return (
        record.state is HealthState.QUARANTINED
        and at_s >= record.quarantine_until_s
        and record.last_detail != "quarantine_expired"
    )

def next_probe_at_s(
    record: EpisodeRecord, config: ConfigSnapshot,
    *,
    quota_hold_until_s: float = 0.0,
) -> float:
    """Возвращает момент следующей пробы для текущего эпизода карантина."""
    if (
        record.last_probe_at_s > 0.0
        and record.last_probe_at_s >= record.quarantine_started_at_s
    ):
        base_next = record.last_probe_at_s + config.probe_interval_s
    else:
        first_at = record.quarantine_started_at_s + config.probe_interval_s
        if record.quarantine_until_s > 0.0:
            base_next = min(record.quarantine_until_s, first_at)
        else:
            base_next = first_at
    if config.respect_quota_signal and quota_hold_until_s > 0.0:
        return max(base_next, quota_hold_until_s)
    return base_next

def is_probe_due(
    record: EpisodeRecord,
    at_s: float,
    config: ConfigSnapshot,
    *,
    quota_hold_until_s: float = 0.0,
) -> bool:
    """Проверяет, наступило ли время для следующей пробы."""
    return at_s >= next_probe_at_s(
        record, config, quota_hold_until_s=quota_hold_until_s
    )

def _record_review_after_s(
    record: EpisodeRecord,
    now_s: float,
    config: ConfigSnapshot,
) -> float:
    """Вычисляет ожидание до ближайшего окна пересмотра для одной записи."""
    return max(0.0, next_probe_at_s(record, config) - now_s)

def compute_review_after_s(
    records: Iterable[EpisodeRecord],
    now_s: float,
    config: ConfigSnapshot,
) -> int:
    """Возвращает минимальное ожидание в секундах до ближайшего пересмотра."""
    wait_windows = [
        _record_review_after_s(record, now_s, config)
        for record in records
        if record.state is not HealthState.LIVE
    ]
    if not wait_windows:
        return MIN_RETRY_AFTER_S
    return max(MIN_RETRY_AFTER_S, math.ceil(min(wait_windows)))
