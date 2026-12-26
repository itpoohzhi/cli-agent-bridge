"""Событийная очередь ожидания слота пула с приоритетами и гистерезисом S_eff."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal, TypeAlias

from core.failover_config import FailoverConfig, FailoverConfigError, HysteresisConfig
from core.route_health_policy import normalize_model_route

QueueReason: TypeAlias = Literal[
    "slot_released",
    "client_disconnected",
    "queue_tripped",
    "queue_full",
    "wait_timeout",
    "unclassified_model",
]


@dataclass(frozen=True)
class QueueWaitDecision:
    """Итог ожидания; ``admitted`` разрешает одну новую попытку аренды."""

    admitted: bool
    waited_s: float
    queue_class: str | None
    reason: QueueReason
    s_eff_s: float | None
    tripped: bool


@dataclass(eq=False)
class _Waiter:
    queue_class: str
    priority: int
    sequence: int
    granted: bool = False


class _EffectiveServiceTracker:
    """EMA S_eff с гистерезисом; вызывается только под замком очереди."""

    def __init__(self, config: HysteresisConfig) -> None:
        if not 0 < config.ema_alpha <= 1:
            raise FailoverConfigError("hysteresis.ema_alpha must be in (0, 1]")
        self._config: Final = config
        self._completions: int = 0
        self._breaches: int = 0
        self.s_eff_s: float | None = None
        self.tripped: bool = False

    def record(self, sample_s: float) -> None:
        cfg = self._config
        previous = self.s_eff_s
        current = (
            sample_s
            if previous is None
            else previous + cfg.ema_alpha * (sample_s - previous)
        )
        self.s_eff_s = current
        self._completions += 1
        self._breaches = self._breaches + 1 if current > cfg.trip_s_eff_gt_s else 0
        if self._completions < cfg.min_completions:
            return
        if self.tripped:
            switch = current <= cfg.restore_s_eff_le_s
        else:
            switch = self._breaches >= cfg.consecutive_breaches
        if switch:
            # Каждое состояние заново набирает min_completions: защита от дребезга.
            self.tripped = not self.tripped
            self._completions = 0
            self._breaches = 0


class PoolWaitQueue:
    """Очередь одного общего пула слотов.

    Очередь не владеет слотами: источник истины — аренда пула. Вызывающий
    встаёт сюда после отказа аренды и при ``admitted`` пробует её снова.
    """

    def __init__(
        self, config: FailoverConfig, *, disconnect_poll_s: float | None = None
    ) -> None:
        poll_s = config.budgets.disconnect_poll_s if disconnect_poll_s is None else disconnect_poll_s
        if not (math.isfinite(poll_s) and poll_s > 0):
            raise ValueError("disconnect_poll_s must be finite and positive")
        self._disconnect_poll_s: Final = poll_s
        self._classes: Final = config.queue_classes
        self._class_by_model: Final[dict[str, str]] = {}
        for name, settings in self._classes.items():
            for model in settings.models:
                if self._class_by_model.setdefault(model.lower(), name) != name:
                    raise FailoverConfigError(f"Model {model} is in several classes")
        self._lowest_priority: Final = min(
            settings.priority for settings in self._classes.values()
        )
        self._changed: Final = threading.Condition()
        self._tracker: Final = _EffectiveServiceTracker(config.hysteresis)
        self._waiters: Final[list[_Waiter]] = []
        self._sequence: int = 0
        self._unclaimed_releases: int = 0
        history_limit = sum(settings.max_depth for settings in self._classes.values())
        self._unclaimed_release_seqs: Final[deque[int]] = deque(
            maxlen=max(1, history_limit)
        )

    def classify_model(self, model: str) -> str | None:
        """Класс модели (суффикс effort не важен) либо ``None`` вне политики."""
        try:
            route = normalize_model_route(model, known_models=self._class_by_model)
        except ValueError:
            return None
        return self._class_by_model.get(route.canonical_model.lower())

    @property
    def tripped(self) -> bool:
        with self._changed:
            return self._tracker.tripped

    def depth(self, queue_class: str) -> int:
        with self._changed:
            return self._depth_locked(queue_class)

    def release_marker(self) -> int:
        """Метка для ``wait_for_slot``: снимать ДО попытки аренды.

        Закрывает гонку, когда слот освободился между отказом аренды и
        постановкой в очередь: иначе пробуждение было бы потеряно.
        """
        with self._changed:
            return self._unclaimed_releases

    def record_completion(self, model: str, effective_s: float) -> None:
        """Учесть завершение: эффективное время слота в секундах."""
        if not math.isfinite(effective_s) or effective_s < 0:
            raise ValueError("effective_s must be finite and non-negative")
        if self.classify_model(model) is None:
            return
        with self._changed:
            self._tracker.record(effective_s)

    def wake_on_release(self, model: str) -> bool:
        """Передать освобождённый моделью слот старшему ожидающему любого класса."""
        if self.classify_model(model) is None:
            return False
        with self._changed:
            return self._grant_next_locked()

    def wait_for_slot(
        self,
        model: str,
        is_disconnected: Callable[[], bool],
        *,
        max_wait_s: float | None = None,
        release_marker: int | None = None,
    ) -> QueueWaitDecision:
        """Дождаться слота; ``max_wait_s`` лишь сужает ``wait_cap_s`` класса.

        При ``max_wait_s <= 0`` очередь не затрагивается: сразу ``wait_timeout``.
        """
        if max_wait_s is not None and math.isnan(max_wait_s):
            raise ValueError("max_wait_s must not be NaN")
        started = time.monotonic()
        queue_class = self.classify_model(model)
        if queue_class is None:
            return self._decide(started, None, "unclassified_model")
        if max_wait_s is not None and max_wait_s <= 0:
            return self._decide(started, queue_class, "wait_timeout")
        # Проба сокета клиента идёт вне замка: она не должна тормозить очередь.
        if is_disconnected():
            return self._decide(started, queue_class, "client_disconnected")
        cap_s = self._classes[queue_class].wait_cap_s
        deadline = started + (cap_s if max_wait_s is None else min(cap_s, max_wait_s))
        entry = self._enter(queue_class, release_marker)
        if not isinstance(entry, _Waiter):
            return self._decide(started, queue_class, entry)
        reason: QueueReason = "client_disconnected"
        try:
            granted = self._await_grant(entry, deadline, is_disconnected)
            if not is_disconnected():
                reason = "slot_released" if granted else "wait_timeout"
        finally:
            self._leave(entry, used=reason == "slot_released")
        return self._decide(started, queue_class, reason)

    def _enter(
        self, queue_class: str, release_marker: int | None
    ) -> _Waiter | QueueReason:
        settings = self._classes[queue_class]
        with self._changed:
            if self._tracker.tripped and settings.priority == self._lowest_priority:
                return "queue_tripped"
            if self._claim_release_locked(release_marker):
                return "slot_released"
            if self._depth_locked(queue_class) >= settings.max_depth:
                return "queue_full"
            self._sequence += 1
            waiter = _Waiter(queue_class, settings.priority, self._sequence)
            self._waiters.append(waiter)
            return waiter

    def _claim_release_locked(self, release_marker: int | None) -> bool:
        """Забрать одно освобождение, случившееся после метки, в обход ожидания."""
        if release_marker is None or any(not w.granted for w in self._waiters):
            return False
        for index, seq in enumerate(self._unclaimed_release_seqs):
            if seq > release_marker:
                del self._unclaimed_release_seqs[index]
                return True
        return False

    def _await_grant(
        self, waiter: _Waiter, deadline: float, is_disconnected: Callable[[], bool]
    ) -> bool:
        while True:
            with self._changed:
                if waiter.granted:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                _ = self._changed.wait(timeout=min(remaining, self._disconnect_poll_s))
            # Вне замка; выданный ушедшему клиенту слот вернёт ``_leave``.
            if is_disconnected():
                return False

    def _leave(self, waiter: _Waiter, *, used: bool) -> None:
        with self._changed:
            self._waiters.remove(waiter)
            # Слот, выданный ушедшему клиенту (в том числе в миг таймаута),
            # переходит следующему, а не теряется.
            if waiter.granted and not used:
                _ = self._grant_next_locked()

    def _grant_next_locked(self) -> bool:
        pending = [waiter for waiter in self._waiters if not waiter.granted]
        if not pending:
            self._unclaimed_releases += 1
            self._unclaimed_release_seqs.append(self._unclaimed_releases)
            return False
        best = max(pending, key=lambda waiter: (waiter.priority, -waiter.sequence))
        best.granted = True
        self._changed.notify_all()
        return True

    def _depth_locked(self, queue_class: str) -> int:
        return sum(
            waiter.queue_class == queue_class and not waiter.granted
            for waiter in self._waiters
        )

    def _decide(
        self, started: float, queue_class: str | None, reason: QueueReason
    ) -> QueueWaitDecision:
        with self._changed:
            return QueueWaitDecision(
                admitted=reason == "slot_released",
                waited_s=time.monotonic() - started,
                queue_class=queue_class,
                reason=reason,
                s_eff_s=self._tracker.s_eff_s,
                tripped=self._tracker.tripped,
            )
