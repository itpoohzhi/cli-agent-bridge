"""Владелец состояния допуска тяжёлых вложений: семафоры, слоты и token bucket.

`M-MOD-I4`: всё состояние приватно (`self._heavy_sem`, `self._office_sem`,
`self._total_slots_sem`, `self._bucket_tokens`, `self._lock`); module-level
mutable-коллекций отсутствуют. Очереди нет: отказ — типизированный `429`
`attachment_capacity_exhausted`. Все пороги берутся из `AttachmentSettings`.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final, final

from core.attachment_contract import (
    AttachmentError,
    AttachmentSettings,
    make_attachment_error,
)

__all__ = ("AdmissionLease", "AttachmentAdmission", "acquire_lease")

_TOKEN_COST: Final[int] = 1
_CAP_FLOOR: Final[int] = 1
_RECALIBRATED_CAP: Final[int] = 1
_HEAVY_COUNTER: Final[str] = "heavy"
_OFFICE_COUNTER: Final[str] = "office"
_SLOT_COUNTER: Final[str] = "slot"


def _no_release() -> None:
    """Callback no-op lease: dark launch не блокирует текстовый baseline."""
    return None


@dataclass(frozen=True, slots=True)
class AdmissionLease:
    """Аренда допуска с идемпотентным `release()` и поддержкой context manager."""

    _release_callback: Callable[[], None] = field(default=_no_release)
    _released: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def release(self) -> None:
        """Освобождает захваченные счётчики ровно один раз; повтор — no-op."""
        with self._lock:
            if self._released:
                return
            object.__setattr__(self, "_released", True)
        self._release_callback()

    def __enter__(self) -> AdmissionLease:
        """Возвращает ту же аренду для `with`-блока."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Гарантированно освобождает счётчики при любом выходе."""
        self.release()

    @property
    def released(self) -> bool:
        """Признак уже освобождённой аренды (для тестов и телеметрии)."""
        with self._lock:
            return self._released


@final
class AttachmentAdmission:
    """Единый владелец heavy/Office/slot-бюджетов и token bucket процесса."""

    __slots__ = (
        "_bucket_last",
        "_bucket_tokens",
        "_clock",
        "_effective_heavy_cap",
        "_effective_heavy_threshold",
        "_heavy_inflight",
        "_heavy_sem",
        "_lock",
        "_office_inflight",
        "_office_sem",
        "_recalibrated",
        "_settings",
        "_slot_inflight",
        "_total_slots_sem",
    )

    _settings: AttachmentSettings
    _clock: Callable[[], float]
    _lock: threading.Lock
    _heavy_sem: threading.BoundedSemaphore
    _office_sem: threading.BoundedSemaphore
    _total_slots_sem: threading.BoundedSemaphore
    _effective_heavy_cap: int
    _effective_heavy_threshold: int
    _heavy_inflight: int
    _office_inflight: int
    _slot_inflight: int
    _bucket_tokens: float
    _bucket_last: float
    _recalibrated: bool

    def __init__(
        self,
        settings: AttachmentSettings,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Инициализирует семафоры и bucket из `AttachmentSettings`."""
        self._settings = settings
        self._clock = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        self._heavy_sem = threading.BoundedSemaphore(max(settings.heavy_max_inflight, _CAP_FLOOR))
        self._office_sem = threading.BoundedSemaphore(max(settings.office_max_inflight, _CAP_FLOOR))
        self._total_slots_sem = threading.BoundedSemaphore(max(settings.max_total_slots, _CAP_FLOOR))
        self._effective_heavy_cap = max(settings.heavy_max_inflight, _CAP_FLOOR)
        self._effective_heavy_threshold = settings.heavy_body_threshold_bytes
        self._heavy_inflight = 0
        self._office_inflight = 0
        self._slot_inflight = 0
        self._bucket_tokens = float(settings.heavy_burst)
        self._bucket_last = self._clock()
        self._recalibrated = False

    def is_heavy_request(self, body_bytes: int, has_attachments: bool = False) -> bool:
        """Тяжёлый ли запрос: вложения либо тело выше эффективного порога."""
        return has_attachments or body_bytes >= self._effective_heavy_threshold

    def _refill(self) -> None:
        """Пополняет token bucket по монотонным часам (вызывается под `_lock`)."""
        now = self._clock()
        elapsed = now - self._bucket_last
        if elapsed <= 0.0:
            return
        self._bucket_last = now
        burst = float(self._settings.heavy_burst)
        self._bucket_tokens = min(burst, self._bucket_tokens + elapsed * self._settings.heavy_rate_rps)

    def _try_take_semaphore(self, semaphore: threading.BoundedSemaphore) -> bool:
        """Неблокирующая попытка захвата семафора без очереди ожидания."""
        return semaphore.acquire(blocking=False)

    def _exhausted(self, kind: str, limit: int, body_bytes: int) -> AttachmentError:
        """Типизированный отказ 429 без неограниченной очереди."""
        return make_attachment_error(
            "attachment_capacity_exhausted",
            f"Исчерпана ёмкость допуска: {kind}",
            f"kind={kind} limit={limit} body_bytes={body_bytes}",
        )

    def _take_heavy(self, body_bytes: int) -> None:
        """Захватывает heavy-слот: token bucket, затем семафор."""
        with self._lock:
            self._refill()
            if self._bucket_tokens < _TOKEN_COST:
                raise self._exhausted("heavy_rate", self._settings.heavy_burst, body_bytes)
            if self._heavy_inflight >= self._effective_heavy_cap:
                raise self._exhausted("heavy", self._effective_heavy_cap, body_bytes)
            if not self._try_take_semaphore(self._heavy_sem):
                raise self._exhausted("heavy", self._effective_heavy_cap, body_bytes)
            self._bucket_tokens -= _TOKEN_COST
            self._heavy_inflight += 1

    def _take_office(self, body_bytes: int) -> None:
        """Захватывает Office-слот."""
        with self._lock:
            if self._office_inflight >= self._settings.office_max_inflight:
                raise self._exhausted("office", self._settings.office_max_inflight, body_bytes)
            if not self._try_take_semaphore(self._office_sem):
                raise self._exhausted("office", self._settings.office_max_inflight, body_bytes)
            self._office_inflight += 1

    def _take_slot(self, body_bytes: int) -> None:
        """Захватывает единый слот resident + ephemeral Claude children."""
        with self._lock:
            if self._slot_inflight >= self._settings.max_total_slots:
                raise self._exhausted("slot", self._settings.max_total_slots, body_bytes)
            if not self._try_take_semaphore(self._total_slots_sem):
                raise self._exhausted("slot", self._settings.max_total_slots, body_bytes)
            self._slot_inflight += 1

    def _rollback(self, taken: Sequence[str]) -> None:
        """Откатывает уже захваченные счётчики при отказе на следующем шаге."""
        for kind in reversed(tuple(taken)):
            if kind == _HEAVY_COUNTER:
                self._release_one(self._heavy_sem, _HEAVY_COUNTER)
            elif kind == _OFFICE_COUNTER:
                self._release_one(self._office_sem, _OFFICE_COUNTER)
            else:
                self._release_one(self._total_slots_sem, _SLOT_COUNTER)

    def _release_one(self, semaphore: threading.BoundedSemaphore, counter: str) -> None:
        """Возвращает один семафор и уменьшает соответствующий счётчик под `_lock`."""
        with self._lock:
            semaphore.release()
            if counter == _HEAVY_COUNTER:
                self._heavy_inflight = max(self._heavy_inflight - 1, 0)
            elif counter == _OFFICE_COUNTER:
                self._office_inflight = max(self._office_inflight - 1, 0)
            else:
                self._slot_inflight = max(self._slot_inflight - 1, 0)

    def _make_release(self, taken: tuple[str, ...]) -> Callable[[], None]:
        """Строит callback освобождения; идемпотентность обеспечивает `AdmissionLease`."""

        def release() -> None:
            self._rollback(taken)

        return release

    def _acquire_unchecked(
        self, body_bytes: int, heavy: bool, office: bool, slot: bool
    ) -> AdmissionLease:
        """Захватывает запрошенные бюджеты атомарно либо откатывает всё."""
        taken: list[str] = []
        steps: tuple[tuple[bool, Callable[[int], None], str], ...] = (
            (heavy, self._take_heavy, _HEAVY_COUNTER),
            (office, self._take_office, _OFFICE_COUNTER),
            (slot, self._take_slot, _SLOT_COUNTER),
        )
        try:
            for enabled, step, label in steps:
                if enabled:
                    step(body_bytes)
                    taken.append(label)
        except AttachmentError:
            self._rollback(taken)
            raise
        return AdmissionLease(_release_callback=self._make_release(tuple(taken)))

    def acquire_lease(
        self,
        body_bytes: int,
        *,
        heavy: bool = False,
        office: bool = False,
        slot: bool = False,
    ) -> AdmissionLease:
        """Возвращает аренду либо `429`; при выключенном флаге — no-op lease.

        `body_bytes` попадает в `detail` отказа (429) для телеметрии; классификация
        тяжести выполняется `is_heavy_request` до вызова.
        """
        if not self._settings.heavy_admission_enabled:
            return AdmissionLease()
        return self._acquire_unchecked(body_bytes, heavy, office, slot)

    def record_rss_sample(self, observed_rss_bytes: int, reserved_bytes: int) -> bool:
        """Перекалибровка `G-k2-05`: RSS выше резерва на pct% → heavy cap = 1."""
        if reserved_bytes <= 0:
            return False
        limit = reserved_bytes * (1.0 + self._settings.rss_recalibration_pct / 100.0)
        if observed_rss_bytes <= limit:
            return False
        with self._lock:
            self._effective_heavy_cap = _RECALIBRATED_CAP
            self._recalibrated = True
        return True

    def snapshot(self) -> dict[str, int | float]:
        """Копия счётчиков для телеметрии и тестов (не ссылка на состояние)."""
        with self._lock:
            return {
                "heavy_inflight": self._heavy_inflight,
                "office_inflight": self._office_inflight,
                "slot_inflight": self._slot_inflight,
                "effective_heavy_cap": self._effective_heavy_cap,
                "effective_heavy_threshold": self._effective_heavy_threshold,
                "bucket_tokens": self._bucket_tokens,
                "recalibrated": int(self._recalibrated),
            }


def acquire_lease(
    admission: AttachmentAdmission,
    body_bytes: int,
    heavy: bool = False,
    office: bool = False,
) -> AdmissionLease:
    """Удобная обёртка: аренда без явного управления единым слотом."""
    return admission.acquire_lease(body_bytes, heavy=heavy, office=office)
