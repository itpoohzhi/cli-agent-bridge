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

from core.sq_types import HealthState, Outcome, PairKey

if TYPE_CHECKING:
    from core.quarantine_outcome import QuarantineOutcome, TerminalOutcomeRegistry
    from core.sq_composition import SlidingQuarantineRuntime

_LOGGER = logging.getLogger(__name__)
_FALLBACK_TRANSPORT = "bridge"
_QUOTA_TOKENS = ("429", "quota", "rate_limit", "ratelimit", "weekly limit")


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


def _is_quota_reason(reason: str) -> bool:
    """Определяет квотную/429-причину отказа (без model_penalized)."""
    lower = reason.lower() if reason else ""
    return any(tok in lower for tok in _QUOTA_TOKENS)


def configured_active_transports(model_entry: object) -> tuple[str, ...]:
    """Возвращает уникальные активные backend-транспорты из multi-route конфига."""
    routing: object = model_entry.get("routing") if isinstance(model_entry, dict) else None
    routes: object = routing.get("routes") if isinstance(routing, dict) else None
    if not isinstance(routes, list):
        return ()
    seen: set[str] = set()
    result: list[str] = []
    for item in routes:
        if not isinstance(item, dict):
            continue
        backend: object = item.get("backend")
        name = backend.strip().lower() if isinstance(backend, str) else ""
        if not name or name in seen:
            continue
        w_raw: object = item.get("weight")
        if w_raw is not None and (_retry_after_seconds(w_raw) or 0.0) <= 0.0:
            continue
        seen.add(name)
        result.append(name)
    return tuple(result)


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
        self._quota_expires_fn: Callable[[str], float] | None = None
        self._terminal_lock: threading.Lock = threading.Lock()
        self._terminal_registry: TerminalOutcomeRegistry | None = None

    def set_transport_resolver(self, resolver: Callable[[str], str | None] | None) -> None:
        """Атомарно заменяет резолвер; None отключает динамическое разрешение."""
        with self._resolver_lock:
            self._transport_resolver = resolver

    def set_quota_expires_fn(self, fn: Callable[[str], float] | None) -> None:
        """Атомарно заменяет O(1)-источник срока квоты по model@transport."""
        with self._resolver_lock:
            self._quota_expires_fn = fn

    def _quota_expiry(self, pair: PairKey) -> float:
        """Читает срок квоты O(1); при отсутствии/сбое/non-finite возвращает 0.0."""
        with self._resolver_lock:
            fn = self._quota_expires_fn
        if fn is None:
            return 0.0
        try:
            raw: object = fn(f"{pair.model_id}@{pair.transport_id}")
        except Exception as exc:  # noqa: BLE001 - сбой кэша квот не роняет hot path
            _LOGGER.debug("Quota expiry failed for %s@%s: %s", pair.model_id, pair.transport_id, exc)
            return 0.0
        return _retry_after_seconds(raw) or 0.0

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

    def _read_state(self, runtime: SlidingQuarantineRuntime, pair: PairKey, now: float | None = None) -> _SQState:
        """Снимает снимок SQ-пары с учётом квот без изменения записи."""
        ts = time.time() if now is None else now
        decision = runtime.decide_route(pair.model_id, pair.transport_id)
        record = runtime.owner.snapshot(pair)
        respect = bool(getattr(getattr(runtime, "_config", None), "respect_quota_signal", True))
        rec_q = record.quarantine_until_s if record is not None else 0.0
        if respect:
            hold_raw: object = getattr(record, "quota_hold_until_s", 0.0) if record is not None and record.state is not HealthState.LIVE else 0.0
            effective_until = max(rec_q, _retry_after_seconds(hold_raw) or 0.0, self._quota_expiry(pair))
            is_penalized = (not decision.allow) or (effective_until > ts)
        else:
            effective_until = rec_q
            is_penalized = not decision.allow
        return _SQState(
            is_penalized=is_penalized,
            fails=record.consecutive_failures if record is not None else 0,
            penalized_until=effective_until,
            last_outcome=record.last_outcome if record is not None else None,
        )

    def status(self, runtime: SlidingQuarantineRuntime, pair: PairKey, model: str) -> dict[str, object]:
        """Проецирует SQ-состояние на legacy-форму статуса без истечения записи."""
        now = time.time()
        state = self._read_state(runtime, pair, now)
        last_outcome = state.last_outcome
        return {
            "model": model,
            "fails": state.fails,
            "is_penalized": state.is_penalized,
            "remaining_cooldown": max(0.0, state.penalized_until - now) if state.is_penalized else 0.0,
            "penalized_until": state.penalized_until,
            "last_fail_at": 0.0,
            "last_error": last_outcome.value if last_outcome is not None and last_outcome != Outcome.SUCCESS else None,
        }

    def admin_snapshot_entries(
        self, runtime: SlidingQuarantineRuntime, now_s: float
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        """Снимает административный снимок карантина без изменения SQ-состояния."""
        from core.quarantine_projection import build_sq_capacity_summary, project_sq_admin_entry

        records, max_pairs = runtime.owner.snapshot_records_readonly()
        non_live = sum(1 for r in records if r.state is not HealthState.LIVE)
        cap = build_sq_capacity_summary(tracked_pairs=len(records), max_pairs=max_pairs, non_live_pairs=non_live)
        respect = bool(getattr(getattr(runtime, "_config", None), "respect_quota_signal", True))
        entries: list[dict[str, object]] = []
        for rec in records:
            effective_until = (max(rec.quarantine_until_s, rec.quota_hold_until_s, self._quota_expiry(rec.pair))
                               if respect else rec.quarantine_until_s)
            is_penalized = rec.state is not HealthState.LIVE or (respect and effective_until > now_s)
            if is_penalized:
                outcome = rec.last_outcome
                entries.append(project_sq_admin_entry({
                    "model": rec.pair.model_id, "fails": rec.consecutive_failures, "is_penalized": is_penalized,
                    "remaining_cooldown": max(0.0, effective_until - now_s), "penalized_until": effective_until,
                    "last_fail_at": 0.0, "last_error": outcome.value if outcome is not None and outcome != Outcome.SUCCESS else None,
                }, now_s=now_s, state=rec.state.value, last_detail=str(getattr(rec, "last_detail", "") or ""),
                    transport=rec.pair.transport_id, key=f"{rec.pair.model_id}|{rec.pair.transport_id}", probe_ready=None, engine="sq"))
        return entries, cap

    def aggregate_model_status(
        self, runtime: SlidingQuarantineRuntime, model_id: str, model_entry: object
    ) -> dict[str, object]:
        """Агрегирует SQ-статус по активным транспортам multi-route модели."""
        transports = configured_active_transports(model_entry)
        if not transports:
            out = self.status(runtime, self.resolve_pair(model_id, None), model_id)
            out["quarantined_transports"] = ()
            return out
        statuses = [self.status(runtime, self.resolve_pair(model_id, t), model_id) for t in transports]
        is_penalized = all(bool(s["is_penalized"]) for s in statuses)
        penalized_until = min(_retry_after_seconds(s["penalized_until"]) or 0.0 for s in statuses) if is_penalized else 0.0
        fails = 0
        for s in statuses:
            raw_f = s["fails"]
            if isinstance(raw_f, int) and not isinstance(raw_f, bool):
                fails += raw_f
        return {
            "model": model_id,
            "fails": fails,
            "is_penalized": is_penalized,
            "remaining_cooldown": max(0.0, penalized_until - time.time()) if is_penalized else 0.0,
            "penalized_until": penalized_until,
            "last_fail_at": 0.0,
            "last_error": next((s["last_error"] for s in statuses if s["last_error"] is not None), None),
            "quarantined_transports": tuple(sorted(t for t, s in zip(transports, statuses, strict=True) if s["is_penalized"])),
        }

    def record_failure(
        self, runtime: SlidingQuarantineRuntime, pair: PairKey,
        quota_reset_seconds: float | None, *, error_reason: str = "",
    ) -> tuple[bool, int, float]:
        """Записывает FAIL_429/FAIL_OTHER с валидированным Retry-After и возвращает статус."""
        outcome = Outcome.FAIL_429 if _is_quota_reason(error_reason) else Outcome.FAIL_OTHER
        retry_after = _retry_after_seconds(quota_reset_seconds)
        respect = bool(getattr(getattr(runtime, "_config", None), "respect_quota_signal", True))
        if respect and retry_after is None and outcome is Outcome.FAIL_429:
            rem = max(0.0, self._quota_expiry(pair) - time.time())
            retry_after = rem if rem > 0.0 else None
        if retry_after is None:
            runtime.record_outcome(pair, outcome)
        else:
            runtime.record_outcome(pair, outcome, retry_after_s=retry_after)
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
