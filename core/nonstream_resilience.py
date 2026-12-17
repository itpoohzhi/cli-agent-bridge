"""Контракт повторов для внутренней агрегации non-stream ответа."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Mapping, Protocol

_MAX_RETRIES_NAME = "BRIDGE_NONSTREAM_INCOMPLETE_RETRY_MAX"
_MAX_INFLIGHT_NAME = "BRIDGE_NONSTREAM_RETRY_MAX_INFLIGHT"
_DEFAULT_MAX_RETRIES = 1
_MIN_MAX_RETRIES = 0
_MAX_MAX_RETRIES = 1
_DEFAULT_MAX_INFLIGHT = 4
_MIN_MAX_INFLIGHT = 1
_MAX_MAX_INFLIGHT = 4
_STATELESS_SESSIONS = "none"
_NO_RETRY_HEADER = "x-bridge-no-retry"
_IDEMPOTENCY_HEADERS = (
    "x-request-id",
    "idempotency-key",
    "x-idempotency-key",
)


class _Environment(Protocol):
    def get(self, key: str, default: str = "") -> str: ...


def _retry_limit(raw: object) -> int:
    try:
        value = int(str(raw).strip())
    except ValueError:
        return _DEFAULT_MAX_RETRIES
    if _MIN_MAX_RETRIES <= value <= _MAX_MAX_RETRIES:
        return value
    return _DEFAULT_MAX_RETRIES


def _bulkhead_limit(raw: object) -> int:
    try:
        value = int(str(raw).strip())
    except ValueError:
        return _DEFAULT_MAX_INFLIGHT
    if _MIN_MAX_INFLIGHT <= value <= _MAX_MAX_INFLIGHT:
        return value
    return _DEFAULT_MAX_INFLIGHT


def _header_value(headers: Mapping[str, str], name: str) -> str:
    expected = name.casefold()
    for key, value in headers.items():
        if key.casefold() == expected:
            return value.strip()
    return ""


def nonstream_retry_headers_eligible(headers: Mapping[str, str]) -> bool:
    """Повтор допустим только с ключом идемпотентности и без явного запрета."""
    has_idempotency_key = any(
        _header_value(headers, name) for name in _IDEMPOTENCY_HEADERS
    )
    return (
        _header_value(headers, _NO_RETRY_HEADER) != "1"
        and has_idempotency_key
    )


def should_retry_incomplete_nonstream(
    *,
    internal_stream: bool,
    aggregate_signals: int,
    window_signals: int,
    sessions: str,
    headers: Mapping[str, str],
) -> bool:
    """Разрешает безопасный повтор до первого семантического сигнала."""
    return (
        internal_stream
        and aggregate_signals == 0
        and window_signals == 0
        and sessions == _STATELESS_SESSIONS
        and nonstream_retry_headers_eligible(headers)
    )


@dataclass(frozen=True)
class NonstreamRetryPolicy:
    """Ограничивает повторы незавершённого потока до первого токена."""

    max_retries: int = _DEFAULT_MAX_RETRIES

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_retries, bool)
            or not _MIN_MAX_RETRIES <= self.max_retries <= _MAX_MAX_RETRIES
        ):
            raise ValueError("max_retries должен быть равен 0 или 1")

    @classmethod
    def from_env(cls, environ: _Environment | None = None) -> NonstreamRetryPolicy:
        """Строит политику из переданного окружения или ``os.environ``."""
        source = os.environ if environ is None else environ
        return cls(max_retries=_retry_limit(source.get(_MAX_RETRIES_NAME, "")))


class NonstreamRetryBulkhead:
    """Ограничивает число одновременных повторов одного бэкенда."""

    def __init__(self, max_inflight: int = _DEFAULT_MAX_INFLIGHT) -> None:
        if (
            isinstance(max_inflight, bool)
            or not _MIN_MAX_INFLIGHT <= max_inflight <= _MAX_MAX_INFLIGHT
        ):
            raise ValueError("max_inflight должен быть в диапазоне от 1 до 4")
        self.max_inflight: int = max_inflight
        self._slots: threading.BoundedSemaphore = threading.BoundedSemaphore(
            value=max_inflight
        )

    @classmethod
    def from_env(cls, environ: _Environment | None = None) -> NonstreamRetryBulkhead:
        """Строит ограничитель из переданного окружения или ``os.environ``."""
        source = os.environ if environ is None else environ
        return cls(max_inflight=_bulkhead_limit(source.get(_MAX_INFLIGHT_NAME, "")))

    def try_acquire(self) -> bool:
        """Неблокирующе занимает слот повтора."""
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        """Освобождает ранее занятый слот."""
        self._slots.release()
