"""Тонкий координатор demand-driven standby пула с ограждением поколений политики."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import threading
from typing import Final

from core.stdio_resident.demand_standby_pool import ClaimedSlot, DemandStandbyPool
from core.stdio_resident.pressure_admission import PressureAdmissionRegistry
from core.stdio_resident.resident_accel_policy import ResidentAccelPolicy
from core.stdio_resident.standby_pool_fsm import ProfileKey, StandbyAdapter

__all__ = ["StandbyRuntime", "StandbyRuntimeStats"]

ConfigProvider = Callable[[], tuple[Mapping[str, object], Mapping[str, object]]]

_HARD_MAX_STANDBY_SLOTS: Final[int] = 1
_DEFAULT_DRAIN_TIMEOUT_S: Final[float] = 2.0


@dataclass(frozen=True, slots=True)
class StandbyRuntimeStats:
    """Неизменяемый снимок метрик и поколения политики standby-координатора."""

    policy_generation: int
    policy_digest: str
    max_standby_slots_total: int
    hits: int
    misses: int
    preemptions: int
    flip_drains: int
    live_standby_slots: int


def _as_int(value: object) -> int:
    """Безопасно извлекает целое значение из словаря снимка пула."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _cap_slots(raw_max: int) -> int:
    """Жёстко ограничивает число standby-слотов диапазоном [0, 1]."""
    return min(_HARD_MAX_STANDBY_SLOTS, max(0, raw_max))


class StandbyRuntime:
    """Координатор поверх публичного API DemandStandbyPool с policy-generation fencing."""

    def __init__(
        self,
        adapters: Mapping[str, StandbyAdapter],
        admission: PressureAdmissionRegistry | None = None,
        config_provider: ConfigProvider | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._adapters = dict(adapters)
        self._admission = admission
        self._base_config = config_provider
        self._clock = clock
        self._lock = threading.Lock()
        self._policy_generation = 0
        self._current_policy_digest = ""
        self._enabled = False
        self._max_standby_slots_total = 0
        self._max_standby_rss_mb = 1
        self._hits = 0
        self._misses = 0
        self._preemptions = 0
        self._flip_drains = 0
        self._pool = self._new_pool()

    @property
    def admission(self) -> PressureAdmissionRegistry | None:
        """Возвращает подключённый реестр резервирования памяти."""
        return self._admission

    def _new_pool(self) -> DemandStandbyPool:
        """Создаёт новый экземпляр пула с динамическим ограничением политики."""
        return DemandStandbyPool(
            self._adapters,
            config_provider=self._effective_config,
            clock=self._clock,
        )

    def _effective_config(self) -> tuple[Mapping[str, object], Mapping[str, object]]:
        """Накладывает жёсткие лимиты текущей политики поверх внешнего config_provider."""
        base_env, base_dyn = self._base_config() if self._base_config is not None else ({}, {})
        with self._lock:
            enabled = self._enabled and self._max_standby_slots_total >= 1
            max_rss = max(1, self._max_standby_rss_mb)
        env = dict(base_env)
        dyn = dict(base_dyn)
        # Для DemandStandbyPool лимит должен быть >= 1 (иначе parse_limits откатывается к дефолту); отключение задаётся enabled=False.
        env["BRIDGE_DEMAND_STANDBY_ENABLED"] = "1" if enabled else "0"
        env["BRIDGE_DEMAND_STANDBY_GLOBAL_MAX_SLOTS"] = str(_HARD_MAX_STANDBY_SLOTS)
        env["BRIDGE_DEMAND_STANDBY_MAX_SLOTS_PER_PROFILE"] = str(_HARD_MAX_STANDBY_SLOTS)
        env["BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB"] = str(max_rss)
        dyn["enabled"] = enabled
        dyn["global_max_slots"] = _HARD_MAX_STANDBY_SLOTS
        dyn["max_slots_per_profile"] = _HARD_MAX_STANDBY_SLOTS
        dyn["max_total_rss_mb"] = max_rss
        return env, dyn

    def sync_policy(
        self,
        accel: ResidentAccelPolicy,
        policy_digest: str | None = None,
        *,
        timeout_s: float = _DEFAULT_DRAIN_TIMEOUT_S,
    ) -> bool:
        """Синхронизирует политику и дренирует устаревший пул при смене дайджеста или отключении."""
        effective_digest = policy_digest if policy_digest is not None else accel.policy_digest()
        capped = _cap_slots(accel.max_standby_slots_total)
        new_enabled = bool(accel.demand_standby_enabled) and capped >= 1
        new_max_rss = max(1, accel.max_standby_rss_mb)
        old_pool: DemandStandbyPool | None = None

        with self._lock:
            if self._policy_generation == 0 and not self._current_policy_digest:
                self._policy_generation = 1
                self._current_policy_digest = effective_digest
                self._enabled = new_enabled
                self._max_standby_slots_total = capped
                self._max_standby_rss_mb = new_max_rss
                return False
            digest_changed = effective_digest != self._current_policy_digest
            disabled_flip = self._enabled and not new_enabled
            if not digest_changed and not disabled_flip:
                self._enabled = new_enabled
                self._max_standby_slots_total = capped
                self._max_standby_rss_mb = new_max_rss
                return False
            self._policy_generation += 1
            self._current_policy_digest = effective_digest
            self._enabled = new_enabled
            self._max_standby_slots_total = capped
            self._max_standby_rss_mb = new_max_rss
            self._flip_drains += 1
            old_pool = self._pool
            self._pool = self._new_pool()

        # Гасим старый пул строго вне блокировки, чтобы исключить взаимные блокировки и гонки claim.
        _ = old_pool.drain_and_shutdown(timeout_s=timeout_s)
        return True

    def submit_demand(
        self,
        profile: ProfileKey,
        accel: ResidentAccelPolicy,
        *,
        policy_digest: str | None = None,
    ) -> bool:
        """Подаёт запрос на прогрев профиля при активной политике и ненулевом лимите слотов."""
        _ = self.sync_policy(accel, policy_digest=policy_digest)
        if not accel.demand_standby_enabled or _cap_slots(accel.max_standby_slots_total) < 1:
            return False
        with self._lock:
            pool = self._pool
        pool.submit_demand(profile)
        return True

    def claim(
        self,
        profile: ProfileKey,
        accel: ResidentAccelPolicy,
        *,
        session_key: str | None = None,
        policy_digest: str | None = None,
    ) -> ClaimedSlot | None:
        """Пытается забрать готовый слот под текущим поколением политики и учитывает попадания/промахи."""
        _ = self.sync_policy(accel, policy_digest=policy_digest)
        if not accel.demand_standby_enabled or _cap_slots(accel.max_standby_slots_total) < 1:
            return None
        with self._lock:
            pool = self._pool
        claimed = pool.claim(profile, session_key=session_key)
        with self._lock:
            if claimed is not None:
                self._hits += 1
            else:
                self._misses += 1
        return claimed

    def release_claimed(self, slot_id: str, *, success: bool = True) -> None:
        """Освобождает ранее занятый слот через публичный API текущего пула."""
        with self._lock:
            pool = self._pool
        pool.release_claimed(slot_id, success=success)

    def reap_once(self) -> int:
        """Запускает один цикл сборки просроченных или мёртвых standby-слотов."""
        with self._lock:
            pool = self._pool
        return pool.reap_once()

    def preempt_for_foreground(self, *, timeout_s: float = _DEFAULT_DRAIN_TIMEOUT_S) -> int:
        """Немедленно освобождает standby-слоты в пользу foreground-хода."""
        with self._lock:
            self._preemptions += 1
            old_pool = self._pool
            self._pool = self._new_pool()
        return old_pool.drain_and_shutdown(timeout_s=timeout_s)

    def drain_and_shutdown(self, *, timeout_s: float = _DEFAULT_DRAIN_TIMEOUT_S) -> int:
        """Останавливает текущий пул и гасит все живые standby-слоты."""
        with self._lock:
            self._enabled = False
            old_pool = self._pool
            self._pool = self._new_pool()
        return old_pool.drain_and_shutdown(timeout_s=timeout_s)

    def stats(self) -> StandbyRuntimeStats:
        """Возвращает согласованный снимок статистики без доступа к приватным полям пула."""
        with self._lock:
            pool = self._pool
            gen = self._policy_generation
            digest = self._current_policy_digest
            max_slots = self._max_standby_slots_total
            hits = self._hits
            misses = self._misses
            preemptions = self._preemptions
            flip_drains = self._flip_drains
        snap = pool.snapshot()
        live = _as_int(snap.get("ready", 0)) + _as_int(snap.get("warming", 0))
        return StandbyRuntimeStats(
            policy_generation=gen,
            policy_digest=digest,
            max_standby_slots_total=max_slots,
            hits=hits,
            misses=misses,
            preemptions=preemptions,
            flip_drains=flip_drains,
            live_standby_slots=live,
        )
