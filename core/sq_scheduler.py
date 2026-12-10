"""Потокобезопасная очередь проб с удержанием зависших физических запусков."""

from collections import deque
from dataclasses import dataclass, replace
from threading import Lock
from uuid import uuid4

from core.sq_policy import validate_policy_config
from core.sq_types import ConfigSnapshot, PairKey


@dataclass(frozen=True, slots=True)
class ProbeIntent:
    """Неизменяемое намерение запустить пробу пары в указанной эпохе."""

    pair: PairKey
    epoch: int
    enqueued_at_s: float
    recovery_generation: int = 0


@dataclass(frozen=True, slots=True)
class ProbeLease:
    """Физический запуск; cleanup_deadline_s задаёт длительность очистки."""

    lease_id: str
    pair: PairKey
    epoch: int
    started_at_s: float
    deadline_s: float
    cleanup_deadline_s: float
    hung: bool = False
    recovery_generation: int = 0


class ProbeScheduler:
    """Единолично владеет очередью и запусками, включая зависшие пробы."""

    def __init__(self, config: ConfigSnapshot | None = None) -> None:
        """Получает ограничения из снимка либо канонической политики."""
        self._config = config if config is not None else validate_policy_config()
        self._lock = Lock()
        self._leases: dict[PairKey, ProbeLease] = {}
        self._queue: deque[ProbeIntent] = deque()

    def enqueue(self, pair: PairKey, epoch: int, now_s: float,
                recovery_generation: int = 0) -> bool:
        """Добавляет намерение, исключая дубликаты пары и переполнение."""
        with self._lock:
            if pair in self._leases or any(i.pair == pair for i in self._queue):
                return False
            if len(self._queue) >= self._config.max_probe_intents:
                return False
            self._queue.append(ProbeIntent(pair, epoch, now_s, recovery_generation))
            return True

    def reap_expired_and_hung(
        self, now_s: float
    ) -> tuple[tuple[ProbeIntent, ...], tuple[ProbeLease, ...]]:
        """Удаляет просроченные намерения и отмечает зависания без освобождения."""
        with self._lock:
            return self._reap_locked(now_s)

    def _reap_locked(
        self, now_s: float
    ) -> tuple[tuple[ProbeIntent, ...], tuple[ProbeLease, ...]]:
        """Выполняет очистку под уже захваченным общим замком."""
        dropped: list[ProbeIntent] = []
        retained: deque[ProbeIntent] = deque()
        for intent in self._queue:
            if now_s - intent.enqueued_at_s > self._config.queue_timeout_s:
                dropped.append(intent)
            else:
                retained.append(intent)
        self._queue = retained
        newly_hung: list[ProbeLease] = []
        for pair, lease in self._leases.items():
            if not lease.hung and now_s > lease.deadline_s + lease.cleanup_deadline_s:
                hung_lease = replace(lease, hung=True)
                self._leases[pair] = hung_lease
                newly_hung.append(hung_lease)
        return tuple(dropped), tuple(newly_hung)

    def acquire_next(self, now_s: float) -> ProbeLease | None:
        """Атомарно очищает очередь и выделяет свободный физический слот."""
        with self._lock:
            self._reap_locked(now_s)
            if len(self._leases) >= self._config.max_concurrent_probes:
                return None
            while self._queue:
                intent = self._queue.popleft()
                if intent.pair in self._leases:
                    continue
                lease = ProbeLease(
                    lease_id=uuid4().hex,
                    pair=intent.pair,
                    epoch=intent.epoch,
                    started_at_s=now_s,
                    deadline_s=now_s + self._config.probe_deadline_s,
                    cleanup_deadline_s=self._config.probe_cleanup_s,
                    recovery_generation=intent.recovery_generation,
                )
                self._leases[intent.pair] = lease
                return lease
            return None

    def release(self, lease_id: str) -> bool:
        """Освобождает только запуск с совпавшим уникальным идентификатором."""
        with self._lock:
            for pair, lease in self._leases.items():
                if lease.lease_id == lease_id:
                    del self._leases[pair]
                    return True
            return False

    def active_leases(self) -> tuple[ProbeLease, ...]:
        """Возвращает неизменяемый снимок всех занятых физических слотов."""
        with self._lock:
            return tuple(self._leases.values())

    def queued_intents(self) -> tuple[ProbeIntent, ...]:
        """Возвращает неизменяемый снимок очереди в порядке поступления."""
        with self._lock:
            return tuple(self._queue)

    def stats(self) -> tuple[int, int]:
        """Атомарно возвращает число занятых слотов и ожидающих намерений."""
        with self._lock:
            return len(self._leases), len(self._queue)

    def cancel_pair(self, pair: PairKey) -> tuple[ProbeLease, ...]:
        """Drop queued work; physical leases remain occupied until release."""
        with self._lock:
            self._queue = deque(i for i in self._queue if i.pair != pair)
            return tuple(lease for lease in self._leases.values() if lease.pair == pair)

    def cancel_transport(self, transport_id: str) -> tuple[ProbeLease, ...]:
        """Invalidate pending binding work without freeing physical resources."""
        with self._lock:
            self._queue = deque(i for i in self._queue if i.pair.transport_id != transport_id)
            return tuple(lease for lease in self._leases.values()
                         if lease.pair.transport_id == transport_id)

    def cancel_all(self) -> tuple[ProbeLease, ...]:
        """Discard every intent while retaining occupied physical capacity."""
        with self._lock:
            self._queue.clear()
            return tuple(self._leases.values())
