"""Потокобезопасный concurrency-бюджет перелива в OpenKodo с резервом DeepSeek."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Final, Self

from core.failover_config import OverflowConfig

# Топология blue/green: хаб либо один, либо в паре с соседом.
_SOLO_HUB: Final = 1
_HUB_PAIR: Final = 2


@dataclass(frozen=True)
class OverflowSnapshot:
    """Согласованный снимок локальных лимитов и занятых слотов хаба."""

    limit: int
    ordinary_limit: int
    in_flight: int
    ordinary_in_flight: int


class OverflowPermit:
    """Занятый слот перелива; освобождается ровно один раз."""

    def __init__(self, on_release: Callable[[], None]) -> None:
        self._lock: Final = threading.Lock()
        self._on_release: Callable[[], None] | None = on_release

    def release(self) -> None:
        """Вернуть слот. Повторный вызов безопасен и ничего не делает."""
        with self._lock:
            on_release, self._on_release = self._on_release, None
        if on_release is not None:
            on_release()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


class OverflowBudgetManager:
    """Локальная доля бюджета OpenKodo для одного хаба.

    ``hub_index`` — постоянная позиция хаба в паре: 0 получает ``ceil``-долю,
    1 — ``floor``-долю. Индексы хабов обязаны различаться, иначе сумма долей
    разойдётся с общим бюджетом.
    """

    def __init__(
        self,
        config: OverflowConfig,
        *,
        hub_index: int = 0,
        active_hubs: int = _SOLO_HUB,
    ) -> None:
        if hub_index not in range(_HUB_PAIR):
            raise ValueError(f"hub_index must be below {_HUB_PAIR}")
        self._config: Final = config
        self._hub_index: Final = hub_index
        self._lock: Final = threading.Lock()
        self._split: bool = False
        self._ordinary_in_flight: int = 0
        self._deepseek_in_flight: int = 0
        self.update_topology(active_hubs=active_hubs)

    def update_topology(
        self, *, active_hubs: int, peer_idle_s: float | None = None
    ) -> None:
        """Учесть число активных хабов и простой соседа.

        Два активных хаба всегда держат сплит, каким бы ни был простой соседа.
        Снимается он только при ``active_hubs == 1`` и измеренном простое
        ``peer_idle_s >= dual_hub_step_up_delay_s``: без измерения состояние не
        меняется, у соседа ещё могут доживать запросы. Уже выданные слоты при
        сужении доли не отзываются, новые не выдаются до их освобождения.
        """
        if active_hubs not in (_SOLO_HUB, _HUB_PAIR):
            raise ValueError(f"active_hubs must be {_SOLO_HUB} or {_HUB_PAIR}")
        if peer_idle_s is not None and (math.isnan(peer_idle_s) or peer_idle_s < 0):
            raise ValueError("peer_idle_s must be non-negative")
        with self._lock:
            if active_hubs == _HUB_PAIR:
                self._split = True
            elif peer_idle_s is not None:
                self._split = peer_idle_s < self._config.dual_hub_step_up_delay_s

    def try_acquire(self, *, is_deepseek: bool = False) -> OverflowPermit | None:
        """Занять слот без ожидания; ``None`` — бюджет исчерпан.

        DeepSeek может занять весь локальный лимит, обычный запрос — только
        часть вне резерва.
        """
        with self._lock:
            state = self._snapshot_locked()
            if state.in_flight >= state.limit:
                return None
            if is_deepseek:
                self._deepseek_in_flight += 1
                return OverflowPermit(self._release_deepseek)
            if state.ordinary_in_flight >= state.ordinary_limit:
                return None
            self._ordinary_in_flight += 1
            return OverflowPermit(self._release_ordinary)

    def snapshot(self) -> OverflowSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> OverflowSnapshot:
        limit = self._local_share(self._config.openkodo_overflow_budget)
        # Резерв делится тем же правилом, поэтому сумма обычных долей двух
        # хабов равна общему «бюджет минус резерв».
        reserve = self._local_share(self._config.openkodo_deepseek_reserve)
        return OverflowSnapshot(
            limit=limit,
            ordinary_limit=limit - reserve,
            in_flight=self._ordinary_in_flight + self._deepseek_in_flight,
            ordinary_in_flight=self._ordinary_in_flight,
        )

    def _local_share(self, total: int) -> int:
        if not self._split:
            return total
        floor_share, remainder = divmod(total, _HUB_PAIR)
        return floor_share + (remainder if self._hub_index == 0 else 0)

    def _release_ordinary(self) -> None:
        with self._lock:
            self._ordinary_in_flight -= 1

    def _release_deepseek(self) -> None:
        with self._lock:
            self._deepseek_in_flight -= 1
