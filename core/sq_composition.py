"""Единая точка сборки карантина и узкий фасад для транспортных интеграций."""

import os
import time
from dataclasses import replace
from pathlib import Path
from threading import RLock

from core.sq_cache_lock import LockedCacheMirror
from core.sq_cache_projection import CoalescingCacheProjector
from core.sq_checkpoint import (
    CheckpointEnvelope, HealthCheckpointStore, entries_to_records, records_to_entries,
)
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_epoch import EpochOwner
from core.sq_health_owner import PairHealthOwner
from core.sq_probe_contract import BackendKind, ProbeBackendAdapter, ProbeTarget
from core.sq_probe_dispatch import ProbeDispatcher
from core.sq_probe_gigachat import GigaChatProbeAdapter
from core.sq_probe_http import PassthroughProbeAdapter
from core.sq_probe_stdio import StdioProbeAdapter
from core.sq_scheduler import ProbeLease, ProbeScheduler
from core.sq_transition import EventKind, TransitionEvent
from core.sq_types import Decision, Effect, EffectKind, HealthState, Outcome, PairKey


def _now(now_s: float | None) -> float:
    """Использует настенные секунды, совместимые с долговечными сроками кэша."""
    return time.time() if now_s is None else now_s


class SlidingQuarantineRuntime:
    """Сериализует изменения; транспорт исполняется вне блокировки состояния."""

    def __init__(self, config_adapter: SlidingQuarantineConfigAdapter | None = None,
                 cache_path: str | Path | None = None,
                 checkpoint_path: str | Path | None = None,
                 dispatcher: ProbeDispatcher | None = None) -> None:
        """Собирает владельцев без дисковых записей и неявного запуска проб."""
        self.config_adapter = config_adapter or SlidingQuarantineConfigAdapter()
        self._config = self.config_adapter.current()
        self.epoch_owner = EpochOwner()
        self.owner = PairHealthOwner(self._config, self.epoch_owner.epoch)
        self.scheduler = ProbeScheduler(self._config)
        self._scheduler_config = self._config
        self.dispatcher = dispatcher or ProbeDispatcher()
        if dispatcher is None:
            self.dispatcher.register(BackendKind.PASSTHROUGH, PassthroughProbeAdapter())
            self.dispatcher.register(BackendKind.GIGACHAT_GOPRO_OPENAI, GigaChatProbeAdapter())
            self.dispatcher.register(BackendKind.STDIO_RESIDENT, StdioProbeAdapter())
        path = Path(cache_path or os.environ.get("BRIDGE_QUOTA_CACHE_PATH") or
                    os.path.expanduser("~/.cache/cli-agent-bridge/sq-quota.json"))
        self.mirror = LockedCacheMirror(path, self._config.max_pairs)
        self._checkpoint_path = Path(checkpoint_path or os.environ.get(
            "BRIDGE_SQ_CHECKPOINT_PATH", f"{path}.sq-checkpoint"))
        self.checkpoint = HealthCheckpointStore(self._checkpoint_path)
        self.projector = CoalescingCacheProjector()
        self._transports: dict[str, str] = {kind.value: kind.value for kind in BackendKind}
        self._lock = RLock()
        self._started = False
        self._stopped = False
        self._ticking = False

    def register_transport(self, transport_id: str, backend_kind: str,
                           adapter: ProbeBackendAdapter | None = None) -> None:
        """Привязывает стабильный маршрут к виду либо отдельному адаптеру проб."""
        with self._lock:
            self._transports[transport_id] = backend_kind if adapter is None else transport_id
            if adapter is not None:
                self.dispatcher.register(transport_id, adapter)

    def _reload(self, now: float) -> bool:
        """Применяет настройки и ставит барьер эпохи при выключении."""
        config = self.config_adapter.current(now)
        if config != self._config:
            if self._config.enabled and not config.enabled:
                self.projector.freeze(self.epoch_owner.bump("config_off").epoch)
            self._config = config
            effects = self.owner.update_config(config, self.epoch_owner.epoch, now)
            self._effects(effects, now)
        if config != self._scheduler_config and not self.scheduler.active_leases():
            self.scheduler = ProbeScheduler(config)
            self._scheduler_config = config
        return config.enabled

    def is_enabled(self) -> bool:
        """Проверяет актуальный флаг и применяет переход выключения."""
        with self._lock:
            return self._reload(_now(None))

    def decide_route(self, model_id: str, transport_id: str,
                     now_s: float | None = None) -> Decision:
        """Возвращает решение пары; выключенная политика всегда допускает запрос."""
        pair, now = PairKey(model_id, transport_id), _now(now_s)
        with self._lock:
            if not self._reload(now):
                return Decision(True, "disabled", self.epoch_owner.epoch, pair, HealthState.LIVE)
            return self.owner.decide(pair, now, self.epoch_owner.epoch)

    def record_outcome(self, pair: PairKey, outcome: Outcome,
                       now_s: float | None = None,
                       retry_after_s: float | None = None) -> None:
        """Записывает исход трафика и исполняет эффекты только включённой политики."""
        now = _now(now_s)
        with self._lock:
            if not self._reload(now):
                return
            kind = EventKind.TRAFFIC_SUCCESS if outcome is Outcome.SUCCESS else EventKind.TRAFFIC_FAILURE
            _, effects = self.owner.apply_event(pair, TransitionEvent(
                kind, now, self.epoch_owner.epoch, outcome, retry_after_s))
            self._effects(effects, now)

    def _effects(self, effects: tuple[Effect, ...], now: float) -> None:
        """Проецирует эффекты по текущим версиям и сохраняет единый снимок."""
        for effect in effects:
            record = self.owner.snapshot(effect.pair) if effect.pair is not None else None
            if record is None:
                continue
            stamp = self.epoch_owner.current()
            if effect.kind is EffectKind.MIRROR_CACHE_SET:
                self.projector.enqueue_set(record.pair, effect.at_s + effect.ttl_s,
                                           stamp.boot_id, stamp.epoch, record.version)
            elif effect.kind is EffectKind.MIRROR_CACHE_CLEAR:
                self.projector.enqueue_clear(record.pair, stamp.boot_id, stamp.epoch, record.version)
            elif effect.kind is EffectKind.SCHEDULE_PROBE:
                self.scheduler.enqueue(record.pair, stamp.epoch, now)
        self._drain(now)
        if any(effect.kind is EffectKind.PERSIST_CHECKPOINT for effect in effects):
            self._persist(now)

    def _drain(self, now: float) -> None:
        """Публикует пакет через общий flock; при ошибке сохраняет намерения."""
        deltas = self.projector.drain(self._config.max_pairs)
        if not deltas:
            return
        try:
            self.mirror.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.mirror.apply_deltas(deltas, now)
        except Exception:
            for delta in deltas:
                pair = next((r.pair for r in self.owner.snapshots()
                             if f"{r.pair.model_id}@{r.pair.transport_id}" == delta.cache_key), None)
                if pair is not None:
                    self._requeue(pair, delta.action, delta.expires_at_s)
            raise

    def _requeue(self, pair: PairKey, action: str, expiry: float) -> None:
        """Восстанавливает актуальное намерение после ошибки публикации."""
        record = self.owner.snapshot(pair)
        if record is None:
            return
        stamp = self.epoch_owner.current()
        if action == "set":
            self.projector.enqueue_set(pair, expiry, stamp.boot_id, stamp.epoch, record.version)
        else:
            self.projector.enqueue_clear(pair, stamp.boot_id, stamp.epoch, record.version)

    def _persist(self, now: float) -> None:
        """Публикует снимок состояния текущей загрузки и эпохи."""
        stamp = self.epoch_owner.current()
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self.checkpoint.save(CheckpointEnvelope(
            stamp.boot_id, stamp.epoch, now, records_to_entries(self.owner.snapshots())))

    def tick(self, now_s: float | None = None) -> int:
        """Перезагружает политику и выполняет ограниченную волну однократных проб."""
        now = _now(now_s)
        with self._lock:
            if not self._reload(now) or self._ticking or self._stopped:
                return 0
            self._ticking = True
            scheduler = self.scheduler
        try:
            return self._tick_enabled(scheduler, now)
        finally:
            with self._lock:
                self._ticking = False

    def _tick_enabled(self, scheduler: ProbeScheduler, now: float) -> int:
        """Планирует доступные пары и ограничивает волну числом физических слотов."""
        with self._lock:
            for pair in self.owner.due_probes(now, self.epoch_owner.epoch):
                if self._transports.get(pair.transport_id) not in (None, BackendKind.DROID):
                    scheduler.enqueue(pair, self.epoch_owner.epoch, now)
        count = 0
        for _ in range(self._config.max_concurrent_probes):
            with self._lock:
                if not self._reload(now) or self._stopped:
                    break
                lease = scheduler.acquire_next(now)
                if lease is None:
                    break
            self._dispatch(scheduler, lease, now)
            count += 1
        with self._lock:
            self._drain(now)
        return count

    def _dispatch(self, scheduler: ProbeScheduler, lease: ProbeLease, now: float) -> None:
        """Освобождает аренду при любом исходе и отбрасывает результаты старой эпохи."""
        try:
            with self._lock:
                if not self.epoch_owner.is_current(lease.epoch):
                    return
                target = ProbeTarget(lease.pair, self._transports[lease.pair.transport_id],
                                     True, lease.epoch, self._config.probe_deadline_s,
                                     self._config.probe_cleanup_s)
                self.owner.acquire_probe(lease.pair, now, lease.epoch)
            result = self.dispatcher.dispatch(target, now)
            with self._lock:
                self._reload(now)
                if (result.pair == lease.pair and result.epoch == lease.epoch
                        and self.epoch_owner.accept_probe_result(result)):
                    _, effects = self.owner.apply_probe_result(result)
                    self._effects(effects, now)
        finally:
            scheduler.release(lease.lease_id)

    def unban(self, pair: PairKey, now_s: float | None = None) -> None:
        """Снимает карантин и синхронно удаляет его проекцию."""
        now = _now(now_s)
        with self._lock:
            if self._reload(now):
                _, effects = self.owner.manual_unban(pair, now, self.epoch_owner.epoch)
                self._effects(effects, now)

    def start(self, now_s: float | None = None) -> None:
        """Однократно восстанавливает снимок; старые физические пробы не продолжаются."""
        now = _now(now_s)
        with self._lock:
            if self._started or not self._reload(now):
                return
            saved = self.checkpoint.load()
            if saved is not None:
                self.epoch_owner = EpochOwner(initial_epoch=max(saved.epoch + 1, self.epoch_owner.epoch))
                records = tuple(replace(r, epoch=self.epoch_owner.epoch,
                                        state=HealthState.QUARANTINED if r.state is HealthState.PROBING else r.state)
                                for r in entries_to_records(saved.records))
                self.owner.restore_records(records)
                self.owner.update_config(self._config, self.epoch_owner.epoch, now)
            self.projector.freeze(self.epoch_owner.epoch)
            self._stopped = False
            for record in self.owner.snapshots():
                if record.state is not HealthState.LIVE:
                    self._requeue(record.pair, "set", record.quarantine_until_s)
            self._drain(now)
            self._started = True

    def stop(self, now_s: float | None = None) -> None:
        """Инвалидирует поздние результаты, сохраняет снимок и опустошает проекцию."""
        now = _now(now_s)
        with self._lock:
            if self._stopped or (not self._started and not self._config.enabled):
                return
            self._drain(now)
            self.projector.freeze(self.epoch_owner.bump("stop").epoch)
            self._stopped = True
            self.owner.update_config(self._config, self.epoch_owner.epoch, now)
            self._persist(now)
            self._drain(now)
            self._started = False


_runtime: SlidingQuarantineRuntime | None = None
_RUNTIME_LOCK = RLock()


def get_runtime() -> SlidingQuarantineRuntime:
    """Лениво создаёт единственный экземпляр без запуска фоновых потоков."""
    global _runtime
    with _RUNTIME_LOCK:
        if _runtime is None:
            _runtime = SlidingQuarantineRuntime()
        return _runtime


def reset_runtime_for_tests(runtime: SlidingQuarantineRuntime | None = None) -> None:
    """Сбрасывает ссылку без побочных записей в кэш или рабочий снимок."""
    global _runtime
    with _RUNTIME_LOCK:
        _runtime = runtime
