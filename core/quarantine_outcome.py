"""Чистый терминальный исход запроса и его одноразовая регистрация (AD-001/AD-002)."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType, SimpleNamespace
from typing import Any, SupportsFloat, TypeAlias

from core.local_backpressure import (
    OutcomeScope,
    classify_outcome_scope,
    is_local_backpressure_exception,
    is_local_backpressure_reason,
    local_backpressure_policy,
)
from core.quarantine_machine.config import QuarantineConfig
from core.quota_reset_date import parse_http_date_retry_after

# Наследует эксплуатационный default BRIDGE_TRANSPORT_RETRY_BUCKET_CAPACITY.
DEFAULT_OUTCOME_REGISTRY_MAX_ENTRIES = 100
_QUOTA_STATUSES = (402, 408, 429)  # квотные отказы штрафуются как http_<status>
HeadersOrValue: TypeAlias = (
    Mapping[object, object] | Iterable[tuple[object, object]] | object
)


@dataclass(frozen=True, slots=True)
class QuarantineOutcome:
    """Единственный терминальный факт logical request, а не отдельных route attempts."""

    model_id: str
    request_id: str
    transport: str
    status: int
    error_reason: str
    quota_reset_seconds: float | None

    @property
    def scope(self) -> OutcomeScope:
        """Типизированная область исхода: локальный backpressure или здоровье upstream."""
        return classify_outcome_scope(self.error_reason)


def _find_retry_after(pairs: Iterable[tuple[object, object]]) -> object:
    """Значение первого заголовка Retry-After (регистронезависимо) или None."""
    return next(
        (
            value for name, value in pairs
            if isinstance(name, str) and name.lower() == "retry-after"
        ),
        None,
    )


def _header_value(headers_or_value: HeadersOrValue) -> object:
    if isinstance(headers_or_value, Mapping):
        return _find_retry_after(headers_or_value.items())
    if isinstance(headers_or_value, Iterable) and not isinstance(headers_or_value, (str, bytes)):
        return _find_retry_after(
            item for item in headers_or_value
            if isinstance(item, tuple) and len(item) == 2
        )
    return headers_or_value


def _finite_seconds(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (str, bytes, bytearray, SupportsFloat)):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0.0 else None


def _raw_retry_after_seconds(headers_or_value: HeadersOrValue, now_s: float | None) -> float | None:
    raw = _header_value(headers_or_value)
    seconds = _finite_seconds(raw)
    if seconds is not None:
        return seconds
    return parse_http_date_retry_after(raw, time.time() if now_s is None else now_s)


def parse_retry_after_seconds(
    headers_or_value: HeadersOrValue, cfg: QuarantineConfig, *, now_s: float | None = None
) -> float | None:
    """Ограничивает Retry-After рамками квоты. HTTP-date строго разбирает parse_http_date_retry_after."""
    seconds = _raw_retry_after_seconds(headers_or_value, now_s)
    if seconds is None:
        return None
    return min(float(cfg.QUOTA_RESET_MAX_SECONDS), max(float(cfg.QUOTA_RESET_MIN_SECONDS), seconds))


def _sink_headers(sink: Any) -> object:
    headers = getattr(sink, "response_headers", None)
    if headers is None:
        headers = getattr(sink, "headers", None)
    return headers


def terminal_outcome(
    sink: Any, *, model_id: str, request_id: str, transport: str, now_s: float | None = None
) -> QuarantineOutcome | None:
    """Извлекает исход sink без FSM/I/O; client_gone не является отказом upstream."""
    if bool(getattr(sink, "_client_gone_flag", False)):
        return None
    status = int(getattr(sink, "status", 0) or 0)
    error_fn = getattr(sink, "error_type", None)
    raw_error = error_fn() if callable(error_fn) else ""
    error_reason = str(raw_error) if raw_error else ""
    sink_exc = getattr(sink, "exception", None) or getattr(sink, "error", None)
    if (
        isinstance(sink_exc, BaseException)
        and is_local_backpressure_exception(sink_exc)
        and not is_local_backpressure_reason(error_reason)
    ):
        error_reason = local_backpressure_policy().error_type
    if not error_reason and not 200 <= status < 300:
        error_reason = f"http_{status}"
    raw_retry_after = _raw_retry_after_seconds(_sink_headers(sink), now_s)
    return QuarantineOutcome(
        model_id, request_id, transport, status, error_reason, raw_retry_after
    )


def refusal_view(status: int, headers: object, error_type: str = "") -> SimpleNamespace:
    """Проекция sink/RouteRefusal для terminal_outcome: фактические status и Retry-After отказа."""
    return SimpleNamespace(status=status, response_headers=headers, _client_gone_flag=False, error_type=lambda: error_type)


def penalty_filter(outcome: QuarantineOutcome | None) -> QuarantineOutcome | None:
    """Исход для штрафного трекера: 2xx/5xx/квотные коды; прочие 4xx штрафа не несут."""
    if outcome is None or outcome.scope is OutcomeScope.LOCAL_BACKPRESSURE:
        return None
    if outcome.status in _QUOTA_STATUSES:
        return replace(outcome, error_reason=f"http_{outcome.status}")
    return None if 400 <= outcome.status < 500 else outcome


def apply_outcome(host: Any, outcome: QuarantineOutcome) -> None:
    """v2 -> record_terminal_outcome (transport/quota_reset); v1-трекер -> start_failure/start_success."""
    if (tracker := getattr(host, "_PENALTY_TRACKER", None)) is None:
        return
    if callable(terminal := getattr(tracker, "record_terminal_outcome", None)):
        terminal(outcome)
    elif outcome.error_reason or not 200 <= outcome.status < 300:
        tracker.record_start_failure(outcome.model_id, outcome.error_reason)
    else:
        tracker.record_start_success(outcome.model_id)


class TerminalOutcomeRegistry:
    """Единолично владеет idempotency-записями; capacity задаёт конфигурация владельца."""

    def __init__(self, max_entries: int = DEFAULT_OUTCOME_REGISTRY_MAX_ENTRIES) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._max_entries: int = max_entries
        self._outcomes: dict[str, QuarantineOutcome] = {}
        self._lock: threading.Lock = threading.Lock()

    def _evict_completed(self) -> None:
        """Все хранимые записи терминальны; in-flight запросы в реестр не добавляются."""
        while len(self._outcomes) > self._max_entries:
            oldest_request_id = next(iter(self._outcomes))
            del self._outcomes[oldest_request_id]

    def record_once(self, outcome: QuarantineOutcome) -> bool:
        """Сохраняет первый исход request_id; повторы не усиливают штраф и не меняют порядок."""
        with self._lock:
            if outcome.request_id in self._outcomes:
                return False
            self._outcomes[outcome.request_id] = outcome
            self._evict_completed()
            return True

    def release_probe(self, request_id: str) -> bool:
        """Идемпотентно удаляет diagnostic/idempotency marker при release владельцем запроса."""
        with self._lock:
            return self._outcomes.pop(request_id, None) is not None

    def snapshot(self) -> Mapping[str, QuarantineOutcome]:
        """Read-only shallow copy: внутренний словарь и его мутации наружу не доступны."""
        with self._lock:
            return MappingProxyType(dict(self._outcomes))
