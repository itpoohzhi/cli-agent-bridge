from __future__ import annotations

# Тонкий адаптер арендованной корреляционной привязки к изолированному шлюзу.

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import os
import secrets
import threading
import time
from typing import Final
from urllib.parse import urlsplit

from core.agy_trace_v2 import (
    CORRELATION_HEADER,
    HopRecord,
    TraceSpan,
    validate_correlation_id,
)

ENV_LEASE_TTL_S: Final[str] = "BRIDGE_AGY_TRACE_LEASE_TTL_S"
# Derived from live Helium snapshot OPEN-15: max=1522.649s + ~18% safety margin (old 300s < p99=696.575s).
DEFAULT_LEASE_TTL_S: Final[float] = 1800.0
LEASE_HEADER: Final[str] = "X-Gateway-Lease-Id"
GATEWAY_HOP: Final[str] = "gateway"

_NS_PER_SECOND: Final[int] = 1_000_000_000
_MAX_TTL_NS: Final[int] = 1 << 62
# 64-bit random hex entropy combined with monotonic epoch counter.
_LEASE_TOKEN_BYTES: Final[int] = 8
_ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
_MANAGED_HEADERS_LOWER: Final[frozenset[str]] = frozenset(
    {CORRELATION_HEADER.lower(), LEASE_HEADER.lower()}
)


class LeaseError(ValueError):
    """Ошибка валидации или жизненного цикла аренды корреляции шлюза."""


@dataclass(frozen=True, slots=True)
class GatewayTraceBinding:
    """Неизменяемый снимок арендованной привязки correlation_id к gateway_url."""

    correlation_id: str
    lease_id: str
    gateway_url: str
    epoch: int
    created_ns: int
    expires_ns: int
    revoked: bool = False


def _validate_ttl_ns(value: float) -> int:
    """Проверяет TTL и переводит его в наносекунды в безопасном диапазоне."""
    from fractions import Fraction

    raw_value: object = value
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise LeaseError("TTL must be a positive finite number")
    try:
        is_valid = math.isfinite(raw_value) and raw_value > 0.0
    except (OverflowError, ValueError) as exc:
        raise LeaseError("TTL is out of representable range") from exc
    if not is_valid:
        raise LeaseError("TTL must be a positive finite number")
    exact_ns = Fraction(raw_value) * _NS_PER_SECOND
    if exact_ns < Fraction(1) or exact_ns > Fraction(_MAX_TTL_NS):
        raise LeaseError("TTL must be between 1 nanosecond and 2^62 nanoseconds")
    return int(exact_ns)


def _resolve_default_ttl_ns(
    default_ttl_s: float | None,
    env: Mapping[str, str] | None,
) -> int:
    """Определяет TTL по умолчанию в наносекундах: аргумент -> ENV -> fallback."""
    if default_ttl_s is not None:
        return _validate_ttl_ns(default_ttl_s)
    source = os.environ if env is None else env
    raw = source.get(ENV_LEASE_TTL_S)
    if raw is None or not raw.strip():
        return _validate_ttl_ns(DEFAULT_LEASE_TTL_S)
    try:
        parsed = float(raw.strip())
    except ValueError as exc:
        raise LeaseError(f"Invalid {ENV_LEASE_TTL_S} value") from exc
    return _validate_ttl_ns(parsed)


def _has_embedded_credentials(
    netloc: str,
    username: str | None,
    password: str | None,
) -> bool:
    """Возвращает True, если URL содержит встроенные учётные данные."""
    return username is not None or password is not None or "@" in netloc


def _validate_gateway_url(gateway_url: str) -> str:
    """Проверяет URL шлюза: только http(s), валидный хост/порт и без credentials."""
    raw_url: object = gateway_url
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise LeaseError("gateway_url must be a non-empty string")
    cleaned = raw_url.strip()
    if any(ch.isspace() for ch in cleaned):
        raise LeaseError("gateway_url must not contain whitespace")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES or not parsed.hostname:
        raise LeaseError("gateway_url must use http(s) scheme with a valid host")
    if _has_embedded_credentials(parsed.netloc, parsed.username, parsed.password):
        raise LeaseError("gateway_url must not contain embedded credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise LeaseError("gateway_url has an invalid port") from exc
    return cleaned


class GatewayTraceBinder:
    """Потокобезопасный реестр арендованных корреляций шлюза без I/O и фоновых потоков.

    TTL по умолчанию настраивается через аргумент ``default_ttl_s`` или переменную
    окружения ``BRIDGE_AGY_TRACE_LEASE_TTL_S`` (безопасный fallback: ``1800.0`` с).
    """

    __slots__ = ("_default_ttl_ns", "_clock_ns", "_lock", "_epoch", "_bindings")

    def __init__(
        self,
        *,
        default_ttl_s: float | None = None,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._default_ttl_ns: int = _resolve_default_ttl_ns(default_ttl_s, env)
        self._clock_ns: Callable[[], int] = clock_ns
        self._lock: threading.Lock = threading.Lock()
        self._epoch: int = 0
        self._bindings: dict[str, GatewayTraceBinding] = {}

    def acquire(
        self,
        correlation_id: str,
        gateway_url: str,
        *,
        ttl_s: float | None = None,
    ) -> GatewayTraceBinding:
        """Выдаёт новую аренду корреляции для валидного gateway_url."""
        valid_cid = validate_correlation_id(correlation_id)
        if valid_cid is None:
            raise LeaseError("Invalid correlation_id")
        clean_url = _validate_gateway_url(gateway_url)
        ttl_ns = (
            self._default_ttl_ns if ttl_s is None else _validate_ttl_ns(ttl_s)
        )
        with self._lock:
            self._epoch += 1
            epoch = self._epoch
            now_ns = self._clock_ns()
            lease_id = f"lease-{epoch}-{secrets.token_hex(_LEASE_TOKEN_BYTES)}"
            binding = GatewayTraceBinding(
                correlation_id=valid_cid,
                lease_id=lease_id,
                gateway_url=clean_url,
                epoch=epoch,
                created_ns=now_ns,
                expires_ns=now_ns + ttl_ns,
                revoked=False,
            )
            self._bindings[lease_id] = binding
            return binding

    def lookup(self, lease_id: str) -> GatewayTraceBinding | None:
        """Возвращает активную неистёкшую и не отозванную аренду либо None."""
        with self._lock:
            binding = self._bindings.get(lease_id)
            if binding is None:
                return None
            if binding.revoked or self._clock_ns() >= binding.expires_ns:
                return None
            return binding

    def release(self, lease_id: str) -> bool:
        """Идемпотентно отзывает и удаляет аренду; True если она существовала."""
        with self._lock:
            return self._bindings.pop(lease_id, None) is not None

    def prune_expired(self) -> int:
        """Лениво удаляет просроченные и отозванные аренды без фоновых потоков."""
        with self._lock:
            now_ns = self._clock_ns()
            expired = [
                lid
                for lid, binding in self._bindings.items()
                if binding.revoked or now_ns >= binding.expires_ns
            ]
            for lid in expired:
                del self._bindings[lid]
            return len(expired)

    def inject_headers(
        self,
        headers: Mapping[str, str],
        lease_id: str,
        gateway_url: str | None = None,
    ) -> dict[str, str]:
        """Копирует заголовки, проверяет активную аренду и проставляет correlation/lease."""
        binding = self.lookup(lease_id)
        if binding is None:
            raise LeaseError("Lease is missing, expired, or revoked")
        if gateway_url is not None:
            clean_url = _validate_gateway_url(gateway_url)
            if clean_url != binding.gateway_url:
                raise LeaseError("gateway_url does not match active lease")
        result = {
            key: value
            for key, value in headers.items()
            if key.lower() not in _MANAGED_HEADERS_LOWER
        }
        result[CORRELATION_HEADER] = binding.correlation_id
        result[LEASE_HEADER] = binding.lease_id
        return result

    def start_gateway_span(
        self,
        lease_id: str,
        *,
        clock_ns: Callable[[], int] | None = None,
    ) -> TraceSpan:
        """Открывает gateway-спан, привязанный к активной аренде."""
        binding = self.lookup(lease_id)
        if binding is None:
            raise LeaseError("Lease is missing, expired, or revoked")
        span = TraceSpan.start(
            correlation_id=binding.correlation_id,
            hop=GATEWAY_HOP,
            clock_ns=self._clock_ns if clock_ns is None else clock_ns,
        )
        span.bind_lease(binding.lease_id)
        return span

    def record_gateway_hop(
        self,
        lease_id: str,
        span: TraceSpan,
        *,
        http_status: int | None = None,
        not_reached: bool = False,
    ) -> HopRecord:
        """Фиксирует observed или not_reached хоп строго по correlation_id аренды."""
        binding = self.lookup(lease_id)
        if binding is None:
            raise LeaseError("Lease is missing, expired, or revoked")
        if span.correlation_id != binding.correlation_id:
            raise LeaseError("Span correlation_id does not match active lease")
        if span.hop != GATEWAY_HOP:
            raise LeaseError("Span hop must be 'gateway'")
        if span.lease_id != binding.lease_id:
            raise LeaseError("Span lease_id does not match active lease")
        if not_reached:
            return HopRecord(
                correlation_id=binding.correlation_id,
                hop=span.hop,
                status="not_reached",
                start_ns=None,
                first_byte_ns=None,
                end_ns=None,
                dur_ms=None,
                ttft_ms=None,
                http_status=http_status,
                detail=None,
                model=span.model,
                client=span.client,
            )
        return span.finish(http_status=http_status)


__all__ = [
    "DEFAULT_LEASE_TTL_S",
    "ENV_LEASE_TTL_S",
    "GATEWAY_HOP",
    "GatewayTraceBinder",
    "GatewayTraceBinding",
    "LEASE_HEADER",
    "LeaseError",
]
