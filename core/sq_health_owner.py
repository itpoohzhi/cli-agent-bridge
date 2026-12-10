"""Потокобезопасный владелец ограниченного состояния скользящего карантина."""

from dataclasses import asdict, replace
from threading import RLock

from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_transition import EventKind, PairHealthRecord, TransitionEvent, transition
from core.sq_types import (
    ConfigSnapshot,
    Decision,
    Effect,
    HealthState,
    Outcome,
    PairKey,
    ProbeResult,
)
from core.sq_window import WindowState, prune_window


class PairHealthOwner:
    """Хранит записи; возраст определяется порядком первого добавления пары."""

    def __init__(self, config: ConfigSnapshot | None = None, epoch: int = 0) -> None:
        """Принимает проверяемые настройки без обращения к окружению или диску."""
        self._config: ConfigSnapshot = validate_policy_config(
            asdict(config) if config is not None else None
        )
        self._epoch: int = epoch
        self._records: dict[PairKey, PairHealthRecord] = {}
        self._lock: RLock = RLock()

    def snapshot(self, pair: PairKey) -> PairHealthRecord | None:
        """Возвращает неизменяемую запись либо отсутствие пары."""
        with self._lock:
            return self._records.get(pair)

    def snapshots(self) -> tuple[PairHealthRecord, ...]:
        """Копирует состав хранилища в неизменяемый кортеж."""
        with self._lock:
            return tuple(self._records.values())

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
            if (
                record is None
                and len(self._records) >= self._config.max_pairs
                and self._oldest_live() is None
            ):
                return Decision(
                    False, "capacity_exhausted", epoch, pair, HealthState.QUARANTINED
                )
            state = record.state if record is not None else HealthState.LIVE
            return Decision(
                state is HealthState.LIVE, state.value.lower(), epoch, pair, state
            )

    def _oldest_live(self) -> PairKey | None:
        """Находит старейшую доступную пару без изменения защищённых записей."""
        live = (r.pair for r in self._records.values() if r.state is HealthState.LIVE)
        return next(live, None)

    def _evict_oldest(self) -> bool:
        """Вытесняет только LIVE; при полной защищённой ёмкости отказывает."""
        victim = self._oldest_live()
        if victim is None:
            return False
        del self._records[victim]
        return True

    def _store(self, record: PairHealthRecord) -> bool:
        """Сохраняет запись под внешней блокировкой, соблюдая предел ёмкости."""
        if (
            record.pair not in self._records
            and len(self._records) >= self._config.max_pairs
        ):
            if not self._evict_oldest():
                return False
        self._records[record.pair] = record
        return True

    def apply_event(
        self, pair: PairKey, event: TransitionEvent
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Атомарно применяет чистый автомат и сохраняет его результат."""
        with self._lock:
            record = self._records.get(pair)
            if record is None:
                record = PairHealthRecord(
                    pair=pair, epoch=self._epoch if event.epoch is None else event.epoch
                )
            updated, effects = transition(record, event, self._config)
            if updated is record and not effects:
                return record, ()
            stored = self._store(updated)
            return updated, effects if stored else ()

    def record_traffic_success(
        self, pair: PairKey, at_s: float, epoch: int
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт автомату успешный исход пользовательского запроса."""
        return self.apply_event(
            pair, TransitionEvent(EventKind.TRAFFIC_SUCCESS, at_s, epoch)
        )

    def record_traffic_failure(
        self,
        pair: PairKey,
        outcome: Outcome,
        at_s: float,
        epoch: int,
        retry_after_s: float | None = None,
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт ошибку вместе с рекомендуемым сроком повторного запроса."""
        return self.apply_event(
            pair,
            TransitionEvent(
                EventKind.TRAFFIC_FAILURE, at_s, epoch, outcome, retry_after_s
            ),
        )

    def due_probes(self, now_s: float, epoch: int) -> tuple[PairKey, ...]:
        """Возвращает пары с намерением пробы, не захватывая аренду."""
        with self._lock:
            if not self._config.enabled:
                return ()
            event = TransitionEvent(EventKind.PROBE_DUE, now_s, epoch)
            return tuple(
                r.pair
                for r in self._records.values()
                if transition(r, event, self._config)[1]
            )

    def reconcile_expiries(
        self,
        now_s: float,
        epoch: int,
        pair: PairKey | None = None,
    ) -> tuple[Effect, ...]:
        """Recover expired cooldowns explicitly; physical PROBING leases remain protected.

        The caller executes returned effects before publishing admission changes.
        A recovered record's generation fences queued work and active completions.
        """
        with self._lock:
            if not self._config.enabled or epoch != self._epoch:
                return ()
            records = (
                self._records.values()
                if pair is None
                else (r for r in (self._records.get(pair),) if r is not None)
            )
            effects: list[Effect] = []
            for record in records:
                _, emitted = self.apply_event(
                    record.pair,
                    TransitionEvent(EventKind.QUARANTINE_EXPIRED, now_s, epoch),
                )
                effects.extend(emitted)
            return tuple(effects)

    def acquire_probe(
        self,
        pair: PairKey,
        at_s: float,
        epoch: int,
        recovery_generation: int = 0,
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Validate the queued generation and return the dispatch generation snapshot."""
        return self.apply_event(
            pair,
            TransitionEvent(
                EventKind.PROBE_LEASE_ACQUIRED,
                at_s,
                epoch,
                recovery_generation=recovery_generation,
            ),
        )

    def apply_probe_result(
        self,
        result: ProbeResult,
        recovery_generation: int = 0,
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Require the captured generation after recovery; untagged legacy work is gen 0."""
        return self.apply_event(
            result.pair,
            TransitionEvent(
                EventKind.PROBE_RESULT,
                result.at_s,
                result.epoch,
                result.outcome,
                result.retry_after_s,
                result.detail,
                recovery_generation=recovery_generation,
            ),
        )

    def manual_unban(
        self, pair: PairKey, at_s: float, epoch: int
    ) -> tuple[PairHealthRecord, tuple[Effect, ...]]:
        """Передаёт явное снятие карантина чистому автомату."""
        return self.apply_event(
            pair, TransitionEvent(EventKind.MANUAL_UNBAN, at_s, epoch)
        )

    def update_config(
        self, config: ConfigSnapshot, new_epoch: int, at_s: float
    ) -> tuple[Effect, ...]:
        """Меняет настройки и эпоху; отключение снимает карантин у всех пар."""
        validated = validate_policy_config(asdict(config))
        with self._lock:
            if (
                validated.enabled
                and sum(
                    record.state is not HealthState.LIVE
                    for record in self._records.values()
                )
                > validated.max_pairs
            ):
                raise PolicyValidationError(
                    "max_pairs: ёмкость меньше числа защищённых пар"
                )
            previous = self._config
            self._config = validated
            self._epoch = new_epoch
            # Expansion may expose history already pruned under the previous horizon.
            incomplete_until = at_s + validated.window_s if validated.window_s > previous.window_s else 0.0
            effects: list[Effect] = []
            for pair, record in self._records.items():
                if not validated.enabled and (previous.enabled or record.state is not HealthState.LIVE):
                    record, emitted = transition(
                        record,
                        TransitionEvent(EventKind.CONFIG_OFF, at_s, record.epoch),
                        validated,
                    )
                    effects.extend(emitted)
                window = prune_window(
                    WindowState(
                        record.samples,
                        record.consecutive_failures,
                        max(record.window_incomplete_until_s, incomplete_until),
                    ),
                    at_s,
                    validated,
                )
                self._records[pair] = replace(
                    record,
                    epoch=new_epoch,
                    samples=window.samples,
                    window_incomplete_until_s=window.window_incomplete_until_s,
                )
            while len(self._records) > validated.max_pairs:
                self._evict_oldest()
            return tuple(effects)

    def restore_records(self, records: tuple[PairHealthRecord, ...]) -> None:
        """Восстанавливает снимки в порядке возраста с обычным вытеснением."""
        with self._lock:
            for record in records:
                self._store(record)
