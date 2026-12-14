"""SQ-делегация legacy-трекера: транспорт, исходы и идемпотентность."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, final

from core.sq_types import Outcome, PairKey

if TYPE_CHECKING:
    from core.quarantine_outcome import QuarantineOutcome, TerminalOutcomeRegistry
    from core.sq_composition import SlidingQuarantineRuntime

_LOGGER = logging.getLogger(__name__)
_FALLBACK_TRANSPORT = "bridge"


def _sanitize_transport(raw: object) -> str | None:
    """Возвращает канонический транспорт без разделителей и HTTP-суффикса."""
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    if not clean or "|" in clean or "*" in clean:
        return None
    clean = clean.removesuffix("-bridge-http")
    return clean if clean else None


def _default_transport() -> str:
    """Берёт настроенный fallback и безопасно сводит некорректное значение к bridge."""
    configured = _sanitize_transport(
        os.environ.get("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT")
    )
    return configured or _FALLBACK_TRANSPORT


def _retry_after_seconds(raw: object) -> float | None:
    """Принимает только конечное неотрицательное число, исключая bool."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        value = float(raw)
    except (OverflowError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0.0 else None


@dataclass(frozen=True, slots=True)
class _SQState:
    """Типизированный снимок SQ-пары для проекции в legacy-статус."""

    is_penalized: bool
    fails: int
    penalized_until: float
    last_outcome: Outcome | None


@final
class ModelPenaltySQ:
    """SQ-делегация без зависимости от legacy JSON-состояния."""

    def __init__(self) -> None:
        self._resolver_lock: threading.Lock = threading.Lock()
        self._transport_resolver: Callable[[str], str | None] | None = None
        self._terminal_lock: threading.Lock = threading.Lock()
        self._terminal_registry: TerminalOutcomeRegistry | None = None

    def set_transport_resolver(
        self, resolver: Callable[[str], str | None] | None
    ) -> None:
        """Атомарно заменяет резолвер; None отключает динамическое разрешение."""
        with self._resolver_lock:
            self._transport_resolver = resolver

    def _resolved_transport(self, model_id: str, transport: str | None) -> str:
        explicit = _sanitize_transport(transport)
        if explicit is not None:
            return explicit
        with self._resolver_lock:
            resolver = self._transport_resolver
        if resolver is not None:
            try:
                resolved = _sanitize_transport(resolver(model_id))
            except Exception as exc:  # noqa: BLE001 - сбой резолвера не роняет hot path
                _LOGGER.debug("Transport resolver failed for %s: %s", model_id, exc)
            else:
                if resolved is not None:
                    return resolved
        return _default_transport()

    def resolve_pair(self, model_id: str, transport: str | None = None) -> PairKey:
        """Приоритет: model|transport -> transport -> resolver -> default."""
        model, separator, embedded = model_id.partition("|")
        if separator:
            explicit = _sanitize_transport(embedded)
            if explicit is not None:
                return PairKey(model, explicit)
        return PairKey(model, self._resolved_transport(model, transport))

    def _read_state(
        self, runtime: SlidingQuarantineRuntime, pair: PairKey
    ) -> _SQState:
        """Снимает типизированный снимок без изменения записи SQ."""
        decision = runtime.decide_route(pair.model_id, pair.transport_id)
        record = runtime.owner.snapshot(pair)
        return _SQState(
            is_penalized=not decision.allow,
            fails=record.consecutive_failures if record is not None else 0,
            penalized_until=(
                record.quarantine_until_s if record is not None else 0.0
            ),
            last_outcome=record.last_outcome if record is not None else None,
        )

    def status(
        self,
        runtime: SlidingQuarantineRuntime,
        pair: PairKey,
        model: str,
    ) -> dict[str, object]:
        """Проецирует SQ-состояние на legacy-форму статуса без истечения записи."""
        state = self._read_state(runtime, pair)
        last_outcome = state.last_outcome
        return {
            "model": model,
            "fails": state.fails,
            "is_penalized": state.is_penalized,
            "remaining_cooldown": (
                max(0.0, state.penalized_until - time.time())
                if state.is_penalized
                else 0.0
            ),
            "penalized_until": state.penalized_until,
            "last_fail_at": 0.0,
            "last_error": (
                last_outcome.value
                if last_outcome is not None and last_outcome != Outcome.SUCCESS
                else None
            ),
        }

    def record_failure(
        self,
        runtime: SlidingQuarantineRuntime,
        pair: PairKey,
        quota_reset_seconds: float | None,
    ) -> tuple[bool, int, float]:
        """Записывает FAIL_OTHER с валидированным Retry-After и возвращает статус."""
        retry_after = _retry_after_seconds(quota_reset_seconds)
        if retry_after is None:
            runtime.record_outcome(pair, Outcome.FAIL_OTHER)
        else:
            runtime.record_outcome(pair, Outcome.FAIL_OTHER, retry_after_s=retry_after)
        state = self._read_state(runtime, pair)
        return (state.is_penalized, state.fails, state.penalized_until)

    def record_success(self, runtime: SlidingQuarantineRuntime, pair: PairKey) -> None:
        """Записывает успешный исход пары."""
        runtime.record_outcome(pair, Outcome.SUCCESS)

    def unban(self, runtime: SlidingQuarantineRuntime, pair: PairKey) -> None:
        """Снимает карантин только с разрешённой парой."""
        runtime.unban(pair)

    def _registry(self) -> TerminalOutcomeRegistry:
        """Лениво импортирует реестр, не тяну quarantine_machine на import модуля."""
        from core.quarantine_outcome import TerminalOutcomeRegistry

        with self._terminal_lock:
            if self._terminal_registry is None:
                self._terminal_registry = TerminalOutcomeRegistry()
            return self._terminal_registry

    def record_terminal_outcome(
        self,
        outcome: QuarantineOutcome,
        record_failure: Callable[..., object],
        record_success: Callable[..., object],
    ) -> bool:
        """Дедуплицирует request_id и передаёт транспорт/квоту в legacy API."""
        if not self._registry().record_once(outcome):
            return False
        if outcome.error_reason or not 200 <= outcome.status < 300:
            _ = record_failure(
                outcome.model_id,
                outcome.error_reason,
                outcome.quota_reset_seconds,
                transport=outcome.transport,
                request_id=outcome.request_id,
            )
        else:
            _ = record_success(
                outcome.model_id,
                transport=outcome.transport,
                request_id=outcome.request_id,
            )
        return True
