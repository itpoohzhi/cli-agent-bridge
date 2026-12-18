from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Final, Unpack, cast

from core.adapter_hooks import HealthDetails
from core.http_server_error import resolved_config_path
from core.log_rotation_adapters import DynamicJsonBoolCache, get_rotation_snapshot
from core.observability_policy import (
    AdapterHealth, ObservabilityEndpointOptions, is_observability_request_allowed,
    parse_observability_schema_version, project_observability_payload, step_token_bucket,
)
from core.p12_flag_and_params import resolve_flag

FLAG_LOOPBACK_OBSERVABILITY: Final[str] = "BRIDGE_LOOPBACK_OBSERVABILITY_ENABLED"
_FLAG_CACHE = DynamicJsonBoolCache()
_LIMITER_LOCK = threading.Lock()

class ObservabilityRateLimiter:
    """Владелец состояния корзины токенов одного сервера."""
    def __init__(self, rate_per_s: float = 10.0, burst: float = 20.0) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._bucket: dict[str, float] = {}
        self._rate_per_s: float = float(rate_per_s)
        self._burst: float = float(burst)

    def allow(self, now_ts: float | None = None) -> bool:
        """Расходует токен под блокировкой и возвращает разрешение."""
        now = time.monotonic() if now_ts is None else now_ts
        with self._lock:
            return step_token_bucket(self._bucket, now, self._rate_per_s, self._burst)

def is_observability_enabled(config_path: Path | None = None) -> bool:
    """Ошибка чтения флага или JSON запрещает доступ."""
    doc, invalid = _FLAG_CACHE.read(resolved_config_path(config_path))
    return resolve_flag(FLAG_LOOPBACK_OBSERVABILITY, doc, os.environ, json_invalid=invalid).enabled

def _error_envelope(message: str, err_type: str, code: int) -> dict[str, object]:
    """Канонический конверт ошибки хаба, включая отказ авторизации."""
    return {"error": {"message": message, "type": err_type, "code": code}}

def _peer_host(handler: Any) -> str | None:  # pyright: ignore[reportExplicitAny, reportAny]
    """Читает IP сокета; неверный адрес не разрешает доступ."""
    addr = cast("object", handler.client_address)
    return str(cast("tuple[object, ...]", addr)[0]) if isinstance(addr, tuple) and addr else None

def _server_limiter(server: object) -> ObservabilityRateLimiter:
    """Получает или создаёт ограничитель сервера под блокировкой."""
    with _LIMITER_LOCK:
        existing = cast("object", getattr(server, "_observability_limiter", None))
        if isinstance(existing, ObservabilityRateLimiter):
            return existing
        created = ObservabilityRateLimiter()
        try:
            setattr(server, "_observability_limiter", created)
        except (AttributeError, TypeError):
            pass  # Для неизменяемого макета используется новый экземпляр.
        return created

def _active_limiter(handler: Any, limiter: ObservabilityRateLimiter | None) -> ObservabilityRateLimiter:  # pyright: ignore[reportExplicitAny, reportAny]
    srv = cast("object", handler.server)
    return limiter if limiter is not None else _server_limiter(srv)

def _admission_snapshot(handler: Any) -> Mapping[str, object]:  # pyright: ignore[reportExplicitAny, reportAny]
    """Читает счётчики допуска; для макетов возвращает пустой снимок."""
    server = cast("object", handler.server)
    snapshot_fn = cast("object", getattr(server, "admission_snapshot", None))
    raw = cast("Callable[[], object]", snapshot_fn)() if callable(snapshot_fn) else None
    return cast("Mapping[str, object]", raw) if isinstance(raw, Mapping) else {}

def _check_access(
    handler: Any,  # pyright: ignore[reportExplicitAny, reportAny]
    config_path: Path | None,
    limiter: ObservabilityRateLimiter | None,
) -> tuple[int, str, str, dict[str, str] | None] | None:
    if not is_observability_enabled(config_path):
        return (401, "unauthorized", "auth_error", None)
    if not is_observability_request_allowed(_peer_host(handler), handler.headers):  # pyright: ignore[reportAny]
        return (403, "forbidden", "forbidden", {"Cache-Control": "no-store"})
    if not _active_limiter(handler, limiter).allow():
        return (429, "rate limit exceeded", "rate_limit_exceeded",
                {"Retry-After": "1", "Cache-Control": "no-store"})
    return None

def _health_details(adapter: object) -> HealthDetails | Mapping[str, object]:
    """Получает диагностический снимок, изолируя отказ хука."""
    try:
        hook = cast("Callable[[], object] | None", getattr(adapter, "health_details", None))
        raw = hook() if callable(hook) else adapter
        if isinstance(raw, HealthDetails):
            return raw
        if isinstance(raw, Mapping):
            return cast("Mapping[str, object]", raw)
    except Exception:
        pass
    return HealthDetails(ready=False)

def _adapter_health(adapters: Mapping[str, object] | None, runtime: object) -> AdapterHealth:
    """Собирает снимки явно переданных адаптеров либо реестра runtime."""
    if adapters is None:
        registry = cast("object", getattr(runtime, "registry", None))
        hook = cast("Callable[[], Iterable[object]] | None", getattr(registry, "adapters", None))
        adapters = {str(getattr(a, "id", "")): a for a in hook()} if callable(hook) else {}
    return {name: _health_details(adapter) for name, adapter in adapters.items()}

def serve_observability_get(
    handler: Any,  # pyright: ignore[reportExplicitAny, reportAny]
    p12_seam: Any,  # pyright: ignore[reportExplicitAny, reportAny]
    config_path: Path | None = None,
    limiter: ObservabilityRateLimiter | None = None,
    **options: Unpack[ObservabilityEndpointOptions],
) -> None:
    """Проверяет доступ и лимит до версии схемы, затем отдаёт безопасный снимок."""
    send = cast("Callable[..., object]", handler._send)
    denied = _check_access(handler, config_path, limiter)
    if denied is not None:
        code, message, err_type, extra = denied
        _ = send(code, _error_envelope(message, err_type, code), extra_headers=extra)
        return
    version = parse_observability_schema_version(str(getattr(cast("object", handler), "path", "")))
    if version is None:
        _ = send(406, _error_envelope("unsupported schema_version", "not_acceptable", 406),
                 extra_headers={"Cache-Control": "no-store"})
        return
    server = cast("object", handler.server)
    health = _adapter_health(options.get("adapters"), getattr(server, "runtime", None)) if version == "2" else None
    seam_counts = cast("Callable[[], object]", p12_seam.snapshot_counts)
    service = options.get("service", "hub")
    payload = project_observability_payload(
        _admission_snapshot(handler), cast("Mapping[str, object]", seam_counts()),
        get_rotation_snapshot(service), service=service, schema_version=version, adapters=health,
    )
    _ = send(200, payload, extra_headers={"Cache-Control": "no-store"})
