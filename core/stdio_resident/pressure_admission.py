"""Потокобезопасный реестр резервирования памяти под нагрузкой для резидентных слотов."""

from __future__ import annotations

from dataclasses import dataclass, replace
import threading
from typing import Literal

from core.agy_resident_home import PoolPolicy, compute_host_budget

__all__ = [
    "AdmissionDecision",
    "AdmissionReason",
    "PressureAdmissionRegistry",
    "ReservationKind",
    "ReservationSnapshot",
]

ReservationKind = Literal["foreground", "standby"]
AdmissionReason = Literal[
    "ok",
    "disabled",
    "low_free_mem",
    "rss_cap_exceeded",
    "standby_preempted",
]


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """Неизменяемый результат проверки допуска и резервирования RSS."""

    admitted: bool
    reason: str
    reservation_id: str | None
    reserved_mb: int
    total_effective_mb: int
    cap_mb: int


@dataclass(frozen=True, slots=True)
class ReservationSnapshot:
    """Снимок активных резервирований памяти в реестре."""

    active_count: int
    foreground_count: int
    standby_count: int
    reserved_mb: int


def _normalize_non_negative(value: int, name: str) -> int:
    """Проверяет тип целого параметра и ограничивает снизу нулём."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an int, not bool")
    return max(0, value)


class PressureAdmissionRegistry:
    """Потокобезопасный реестр активных резервов RSS (без I/O и ожиданий под блокировкой)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reservations: dict[str, tuple[int, ReservationKind]] = {}
        self._seq = 0

    def try_reserve(
        self,
        *,
        kind: ReservationKind,
        reserve_mb: int,
        observed_rss_mb: int,
        total_host_mb: int,
        free_mem_pct: int,
        policy: PoolPolicy,
        min_free_mem_pct: int | None = None,
        enabled: bool = True,
        max_total_rss_mb: int | None = None,
    ) -> AdmissionDecision:
        """Атомарно проверяет бюджет памяти хоста и фиксирует резерв до подтверждённого reap."""
        safe_reserve = _normalize_non_negative(reserve_mb, "reserve_mb")
        safe_observed = _normalize_non_negative(observed_rss_mb, "observed_rss_mb")
        if not enabled:
            return AdmissionDecision(
                admitted=True,
                reason="disabled",
                reservation_id=None,
                reserved_mb=0,
                total_effective_mb=safe_observed,
                cap_mb=0,
            )

        effective_min = policy.min_free_mem_pct if min_free_mem_pct is None else min_free_mem_pct
        if isinstance(effective_min, bool):
            raise ValueError("min_free_mem_pct must be an int, not bool")
        safe_free = max(0, min(100, free_mem_pct))
        safe_total = _normalize_non_negative(total_host_mb, "total_host_mb")
        cap_override = (
            _normalize_non_negative(max_total_rss_mb, "max_total_rss_mb")
            if max_total_rss_mb is not None
            else None
        )

        with self._lock:
            return self._reserve_locked(
                kind=kind,
                safe_reserve=safe_reserve,
                safe_observed=safe_observed,
                safe_total=safe_total,
                safe_free=safe_free,
                effective_min=effective_min,
                policy=policy,
                cap_override=cap_override,
            )

    def _reserve_locked(
        self,
        *,
        kind: ReservationKind,
        safe_reserve: int,
        safe_observed: int,
        safe_total: int,
        safe_free: int,
        effective_min: int,
        policy: PoolPolicy,
        cap_override: int | None,
    ) -> AdmissionDecision:
        """Выполняет чистую проверку бюджета и атомарную запись резерва под self._lock."""
        active_count = len(self._reservations)
        reserved_now = sum(mb for mb, _ in self._reservations.values())
        total_effective = safe_observed + reserved_now + safe_reserve

        # При исчерпанном запасе свободной памяти отказываем fail-closed.
        if effective_min >= 100 or safe_free <= effective_min:
            return AdmissionDecision(False, "low_free_mem", None, 0, total_effective, 0)

        safe_min = max(0, effective_min)
        eff_policy = policy if safe_min == policy.min_free_mem_pct else replace(policy, min_free_mem_pct=safe_min)
        # Четвёртый аргумент compute_host_budget задаёт число активных слотов; RSS сверяется ниже по cap_mb.
        budget = compute_host_budget(eff_policy, safe_total, safe_free, active_count)
        cap_mb = (
            min(budget.max_total_resident_mb, cap_override)
            if cap_override is not None
            else budget.max_total_resident_mb
        )

        if not budget.can_admit:
            reason: AdmissionReason = "low_free_mem" if safe_free <= eff_policy.min_free_mem_pct else "rss_cap_exceeded"
            return AdmissionDecision(False, reason, None, 0, total_effective, cap_mb)

        # Для foreground не удаляем чужие standby-резервы без реального reap: координатор вытесняет их явно.
        if total_effective > cap_mb:
            return AdmissionDecision(False, "rss_cap_exceeded", None, 0, total_effective, cap_mb)

        self._seq += 1
        res_id = f"res-{self._seq}"
        self._reservations[res_id] = (safe_reserve, kind)
        return AdmissionDecision(True, "ok", res_id, safe_reserve, total_effective, cap_mb)

    def release(self, reservation_id: str | None) -> bool:
        """Идемпотентно освобождает резерв после подтверждённого завершения/reap процесса."""
        if reservation_id is None:
            return False
        with self._lock:
            return self._reservations.pop(reservation_id, None) is not None

    def has_standby_reservations(self) -> bool:
        """Сообщает, есть ли в реестре спекулятивные резервы standby для вытеснения."""
        with self._lock:
            return any(kind == "standby" for _, kind in self._reservations.values())

    def preemption_candidates(self) -> tuple[str, ...]:
        """Возвращает идентификаторы активных standby-резервов в порядке регистрации."""
        with self._lock:
            return tuple(res_id for res_id, (_, kind) in self._reservations.items() if kind == "standby")

    def snapshot(self) -> ReservationSnapshot:
        """Возвращает согласованный снимок счётчиков и суммарного зарезервированного RSS."""
        with self._lock:
            foreground_count = 0
            standby_count = 0
            reserved_mb = 0
            for mb, kind in self._reservations.values():
                reserved_mb += mb
                if kind == "foreground":
                    foreground_count += 1
                else:
                    standby_count += 1
            return ReservationSnapshot(
                active_count=foreground_count + standby_count,
                foreground_count=foreground_count,
                standby_count=standby_count,
                reserved_mb=reserved_mb,
            )
