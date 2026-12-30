"""Потокобезопасный владелец ограниченного состояния скользящего карантина."""
from __future__ import annotations

import inspect
import logging
import math
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, replace
from threading import RLock

from core.drain_policy import MIN_RETRY_AFTER_S
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_transition import EventKind, PairHealthRecord, TransitionEvent, transition
from core.sq_types import ConfigSnapshot, Decision, Effect, HealthState, Outcome, PairKey, ProbeResult
from core.sq_window import WindowState, prune_window

_LOG = logging.getLogger(__name__)

def _persist_hold(persist: Callable[..., None], key: str, ev_at_s: float, hold_until_s: float) -> None:
    del ev_at_s
    ttl = max(0.0, hold_until_s - time.time())
    try:
        params = inspect.signature(persist).parameters
        kw = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        use_exp = any(p.kind is inspect.Parameter.VAR_KEYWORD or (n == "expires_at" and p.kind in kw)
                      for n, p in params.items())
    except (TypeError, ValueError):
        use_exp = False
    try:
        persist(key, ttl, expires_at=hold_until_s) if use_exp else persist(key, ttl)
    except Exception as exc:
        _LOG.warning("Cannot persist quota hold for %s (%s)", key, type(exc).__name__)

class PairHealthOwner:
    """Хранит записи; возраст определяется порядком первого добавления пары."""

    def __init__(self, config: ConfigSnapshot | None = None, epoch: int = 0) -> None:
        """Принимает проверяемые настройки без обращения к окружению или диску."""
        raw = asdict(config) if config is not None else None
        self._config: ConfigSnapshot = validate_policy_config(raw)
        self._epoch: int = epoch
        self._records: dict[PairKey, PairHealthRecord] = {}
        self._lock: RLock = RLock()
        self._quota_expires_fn: Callable[[str], float] | None = None
        self._persist_quota_hold_fn: Callable[[str, float], None] | None = None

    @property
    def quota_expires_fn(self) -> Callable[[str], float] | None:
        """Возвращает callback чтения срока квотного удержания."""
        with self._lock:
            return self._quota_expires_fn
    @property
    def persist_quota_hold_fn(self) -> Callable[[str, float], None] | None:
        """Возвращает callback сохранения срока квотного удержания."""
        with self._lock:
            return self._persist_quota_hold_fn
    def set_quota_expires_fn(self, fn: Callable[[str], float] | None) -> None:
        """Задаёт callback чтения срока квоты и сразу гидратирует записи."""
        with self._lock:
            self._quota_expires_fn = fn
            self.hydrate_quota_holds(time.time())
    def set_persist_quota_hold_fn(self, fn: Callable[[str, float], None] | None) -> None:
        """Задаёт callback сохранения срока квотного удержания."""
        with self._lock:
            self._persist_quota_hold_fn = fn

    def _quota_expires(self, pair: PairKey) -> float:
        fn = self._quota_expires_fn
        if fn is None:
            return 0.0
        try:
            val = float(fn(f"{pair.model_id}@{pair.transport_id}"))
        except Exception:
            return 0.0
        return val if math.isfinite(val) else 0.0
    def _effective_hold(self, rec: PairHealthRecord) -> float:
        if not self._config.respect_quota_signal:
            return 0.0
        return max(rec.quota_hold_until_s, self._quota_expires(rec.pair))
    def hydrate_quota_holds(self, now_s: float) -> None:
        """Подтягивает активные сроки квоты в не-LIVE записи."""
        with self._lock:
            if not self._config.respect_quota_signal:
                return
            for pair, rec in tuple(self._records.items()):
                if rec.state is not HealthState.LIVE:
                    exp = self._quota_expires(pair)
                    if exp > now_s and exp > rec.quota_hold_until_s:
                        self._records[pair] = replace(rec, quota_hold_until_s=exp)
    @property
    def max_pairs(self) -> int:
        return self._config.max_pairs
    def snapshot(self, pair: PairKey) -> PairHealthRecord | None:
        """Возвращает неизменяемую запись либо отсутствие пары."""
        with self._lock:
            return self._records.get(pair)
    def snapshots(self) -> tuple[PairHealthRecord, ...]:
        """Копирует состав хранилища в неизменяемый кортеж."""
        with self._lock:
            return tuple(self._records.values())
    def snapshot_records_readonly(self) -> tuple[tuple[PairHealthRecord, ...], int]:
        with self._lock:
            return tuple(self._records.values()), self._config.max_pairs
    def pair_count(self) -> int:
        """Возвращает число записей под блокировкой."""
        with self._lock:
            return len(self._records)

    def decide(self, pair: PairKey, now_s: float, epoch: int) -> Decision:
        """Проверяет допуск без мутаций; вызывающий сначала согласует время."""
        with self._lock:
            if not self._config.enabled:
                return Decision(True, "disabled", epoch, pair, HealthState.LIVE)
            record = self._records.get(pair)
            if (record is None and len(self._records) >= self._config.max_pairs
                    and self._oldest_live() is None):
                return Decision(False, "capacity_exhausted", epoch, pair, HealthState.QUARANTINED)
            state = record.state if record is not None else HealthState.LIVE
            return Decision(state is HealthState.LIVE, state.value.lower(), epoch, pair, state)
    def _oldest_live(self) -> PairKey | None:
        return next((r.pair for r in self._records.values() if r.state is HealthState.LIVE), None)
    def _evict_oldest(self) -> bool:
        victim = self._oldest_live()
        if victim is None:
            return False
        del self._records[victim]
        return True
    def _store(self, record: PairHealthRecord) -> bool:
        full = len(self._records) >= self._config.max_pairs
        if record.pair not in self._records and full and not self._evict_oldest():
            return False
        self._records[record.pair] = record
        return True

    def apply_event(self, pair: PairKey, event: TransitionEvent) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Атомарно применяет чистый автомат и сохраняет его результат."""
        with self._lock:
            record = self._records.get(pair)
            if record is None:
                ep = self._epoch if event.epoch is None else event.epoch
                record = PairHealthRecord(pair=pair, epoch=ep)
            updated, effects = transition(record, event, self._config)
            if updated is record and not effects:
                return record, ()
            return updated, effects if self._store(updated) else ()
    def _apply_with_quota_persist(self, pair: PairKey, ev: TransitionEvent) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        with self._lock:
            respect = self._config.respect_quota_signal
            persist = self._persist_quota_hold_fn if respect and ev.outcome is Outcome.FAIL_429 else None
            prev_exp = self._quota_expires(pair) if persist is not None else 0.0
            updated, effects = self.apply_event(pair, ev)
        if (persist is not None and updated.quota_hold_until_s > ev.at_s
                and updated.quota_hold_until_s > prev_exp):
            _persist_hold(persist, f"{pair.model_id}@{pair.transport_id}", ev.at_s, updated.quota_hold_until_s)
        return updated, effects
    def record_traffic_success(self, pair: PairKey, at_s: float, epoch: int) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт автомату успешный исход пользовательского запроса."""
        return self.apply_event(pair, TransitionEvent(EventKind.TRAFFIC_SUCCESS, at_s, epoch))
    def record_traffic_failure(
        self, pair: PairKey, outcome: Outcome, at_s: float, epoch: int, retry_after_s: float | None = None,
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт ошибку вместе с рекомендуемым сроком повторного запроса."""
        ev = TransitionEvent(EventKind.TRAFFIC_FAILURE, at_s, epoch, outcome, retry_after_s)
        return self._apply_with_quota_persist(pair, ev)

    def due_probes(self, now_s: float, epoch: int) -> tuple[PairKey, ...]:
        """Возвращает пары с намерением пробы, не захватывая аренду."""
        with self._lock:
            if not self._config.enabled:
                return ()
            ev = TransitionEvent(EventKind.PROBE_DUE, now_s, epoch)
            return tuple(
                r.pair for r in self._records.values()
                if not (self._config.respect_quota_signal and self._effective_hold(r) > now_s)
                and transition(r, ev, self._config)[1]
            )

    def reconcile_expiries(self, now_s: float, epoch: int, pair: PairKey | None = None) -> tuple[Effect, ...]:
        """Фиксирует истечение TTL, сохраняя QUARANTINED до пробы/успеха (RATCHET-SQ-PROBE-001)."""
        with self._lock:
            if not self._config.enabled or epoch != self._epoch:
                return ()
            records = (self._records.values() if pair is None
                       else (r for r in (self._records.get(pair),) if r is not None))
            ev = TransitionEvent(EventKind.QUARANTINE_EXPIRED, now_s, epoch)
            effects: list[Effect] = []
            for record in records:
                effects.extend(self.apply_event(record.pair, ev)[1])
            return tuple(effects)

    def acquire_probe(self, pair: PairKey, at_s: float, epoch: int, recovery_generation: int = 0) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Проверяет поколение очереди и возвращает снимок выданной аренды."""
        with self._lock:
            if (self._config.respect_quota_signal and (rec := self._records.get(pair)) is not None
                    and rec.state is not HealthState.LIVE and self._effective_hold(rec) > at_s):
                return rec, ()
            ev = TransitionEvent(EventKind.PROBE_LEASE_ACQUIRED, at_s, epoch, recovery_generation=recovery_generation)
            return self.apply_event(pair, ev)
    def apply_probe_result(self, result: ProbeResult, recovery_generation: int = 0) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Применяет итог пробы с проверкой поколения восстановления."""
        ev = TransitionEvent(EventKind.PROBE_RESULT, result.at_s, result.epoch, result.outcome,
                             result.retry_after_s, result.detail, recovery_generation=recovery_generation)
        return self._apply_with_quota_persist(result.pair, ev)
    def mark_probe_attempt(self, pair: PairKey, at_s: float) -> PairHealthRecord | None:
        """Фиксирует время попытки пробы без смены состояния."""
        with self._lock:
            record = self._records.get(pair)
            if record is None or record.state is HealthState.LIVE or record.last_probe_at_s >= at_s:
                return record
            updated = replace(record, last_probe_at_s=at_s, version=record.version + 1)
            self._store(updated)
            return updated
    def manual_unban(self, pair: PairKey, at_s: float, epoch: int) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт явное снятие карантина чистому автомату."""
        return self.apply_event(pair, TransitionEvent(EventKind.MANUAL_UNBAN, at_s, epoch))

    def _reconfigure_record(
        self, rec: PairHealthRecord, at_s: float, incomplete_until: float, was_enabled: bool,
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        cfg = self._config
        emitted: tuple[Effect, ...] = ()
        if not cfg.enabled and (was_enabled or rec.state is not HealthState.LIVE):
            rec, emitted = transition(rec, TransitionEvent(EventKind.CONFIG_OFF, at_s, rec.epoch), cfg)
        mark = max(rec.window_incomplete_until_s, incomplete_until)
        win = prune_window(WindowState(rec.samples, rec.consecutive_failures, mark), at_s, cfg)
        return replace(rec, epoch=self._epoch, samples=win.samples,
                       window_incomplete_until_s=win.window_incomplete_until_s), emitted

    def update_config(self, config: ConfigSnapshot, new_epoch: int, at_s: float) -> tuple[Effect, ...]:
        """Меняет настройки и эпоху; отключение снимает карантин у всех пар."""
        validated = validate_policy_config(asdict(config))
        with self._lock:
            protected = sum(r.state is not HealthState.LIVE for r in self._records.values())
            if validated.enabled and protected > validated.max_pairs:
                raise PolicyValidationError("max_pairs: ёмкость меньше числа защищённых пар")
            previous = self._config
            self._config, self._epoch = validated, new_epoch
            # Расширение окна может открыть историю, уже усечённую ранее.
            wider = validated.window_s > previous.window_s
            incomplete_until = at_s + validated.window_s if wider else 0.0
            effects: list[Effect] = []
            for pair, record in self._records.items():
                self._records[pair], emitted = self._reconfigure_record(
                    record, at_s, incomplete_until, previous.enabled
                )
                effects.extend(emitted)
            while len(self._records) > validated.max_pairs:
                self._evict_oldest()
            return tuple(effects)

    def restore_records(self, records: tuple[PairHealthRecord, ...]) -> None:
        """Восстанавливает снимки в порядке возраста с обычным вытеснением."""
        with self._lock:
            for record in records:
                self._store(record)
            self.hydrate_quota_holds(time.time())

    def _review_targets(self, rec: PairHealthRecord, now_s: float) -> list[float]:
        cfg = self._config
        probe_valid = math.isfinite(rec.last_probe_at_s) and rec.last_probe_at_s > 0.0
        if rec.state is HealthState.PROBING and probe_valid:
            return [rec.last_probe_at_s + cfg.probe_deadline_s + cfg.probe_cleanup_s]
        targets: list[float] = []
        if math.isfinite(rec.quarantine_until_s) and rec.quarantine_until_s > 0.0:
            targets.append(rec.quarantine_until_s)
        if rec.state is not HealthState.PROBING and probe_valid:
            probe_due = rec.last_probe_at_s + cfg.probe_interval_s
            if probe_due > now_s or not targets:
                targets.append(probe_due)
        return targets

    def next_review_after_s(self, pair: PairKey, now_s: float) -> int:
        """Вычисляет read-only Retry-After (с) по wall-clock шкале без мутаций."""
        with self._lock:
            return self._next_review_after_s_unlocked(pair, now_s)
    def _next_review_after_s_unlocked(self, pair: PairKey, now_s: float) -> int:
        if not self._config.enabled:
            return MIN_RETRY_AFTER_S
        cap = max(MIN_RETRY_AFTER_S, math.ceil(self._config.probe_interval_s))
        rec = self._records.get(pair)
        if rec is None or rec.state is HealthState.LIVE or not math.isfinite(now_s):
            return cap
        if (self._config.respect_quota_signal
                and math.isfinite(hold := self._effective_hold(rec)) and hold > now_s):
            return max(MIN_RETRY_AFTER_S, math.ceil(hold - now_s))
        targets = self._review_targets(rec, now_s)
        if not targets or not math.isfinite(remaining := min(targets) - now_s):
            return cap
        return min(cap, max(MIN_RETRY_AFTER_S, math.ceil(remaining)))
    def min_review_after_s(self, pairs: Iterable[PairKey], now_s: float) -> int:
        """Возвращает минимальный Retry-After по допустимым не-LIVE парам."""
        candidates = tuple(pairs)
        with self._lock:
            if not self._config.enabled:
                return MIN_RETRY_AFTER_S
            cap = max(MIN_RETRY_AFTER_S, math.ceil(self._config.probe_interval_s))
            return min((self._next_review_after_s_unlocked(p, now_s) for p in candidates
                        if (r := self._records.get(p)) is not None
                        and r.state is not HealthState.LIVE), default=cap)
