from __future__ import annotations

# Чистая политика наблюдаемости без ввода-вывода и часов.
# Изменяемым состоянием корзины владеет вызывающая сторона.

import ipaddress
import math
from collections.abc import Callable, Iterable, Mapping
from types import MappingProxyType
from typing import TypedDict, Unpack, cast
from urllib.parse import parse_qs, urlsplit

from core.adapter_hooks import HealthDetails

OBSERVABILITY_SCHEMA_VERSION = "1.0"
OBSERVABILITY_SCHEMA_VERSION_V2 = "2"
AdapterHealth = Mapping[str, HealthDetails | Mapping[str, object]]


class ObservabilityPayloadOptions(TypedDict, total=False):
    """Необязательные именованные параметры проекции."""

    schema_version: str
    adapters: AdapterHealth | None


class ObservabilityEndpointOptions(TypedDict, total=False):
    """Необязательные именованные параметры HTTP-обработчика."""

    adapters: Mapping[str, object] | None
    service: str

ADMISSION_ALLOWLIST_KEYS = (
    "active",
    "idle",
    "total",
    "limit",
    "max_idle_age_s",
    "overloaded_rejects",
)
P12_PGID_ALLOWLIST_KEYS = ("active", "quarantined", "bound")
_ROTATION_KEY_BLOCKLIST = ("path", "token", "secret", "detached_pgids")
_HEALTH_KEY_BLOCKLIST = (
    "path", "home", "dir", "file", "token", "secret", "key", "auth", "cookie",
    "env", "detached_pgids",
)


def is_loopback_ip(peer_host: str | None) -> bool:
    """Проверяет loopback, включая IPv4 в IPv6; мусор отклоняется."""
    raw = (peer_host or "").strip()
    stripped = raw[1:-1] if raw.startswith("[") and raw.endswith("]") else raw
    host = stripped.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = cast("ipaddress.IPv4Address | None", getattr(addr, "ipv4_mapped", None))
    return bool(addr.is_loopback or (mapped is not None and mapped.is_loopback))


_ALLOWED_HEADER_VALS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "origin": ("",),
        "sec-fetch-site": ("", "none", "same-origin"),
        "x-forwarded-for": ("",),
        "forwarded": ("",),
    }
)


def _has_forbidden_security_headers(headers: object) -> bool:
    """Отклоняет неверные контейнеры, дубликаты и опасные значения заголовков."""
    try:
        items_fn = cast("Callable[[], Iterable[object]]", getattr(headers, "items"))
        raw = list(items_fn())
    except (AttributeError, TypeError):
        return True
    seen: set[str] = set()
    for e in raw:
        if not (isinstance(e, tuple) and len(p := cast("tuple[object, ...]", e)) == 2):
            return True
        name = str(p[0]).strip().lower()
        val = str(p[1]).strip().lower()
        if allowed := _ALLOWED_HEADER_VALS.get(name):
            if name in seen or val not in allowed:
                return True
            seen.add(name)
    return False


def is_observability_request_allowed(peer_host: str | None, headers: object) -> bool:
    """Разрешает loopback без межсайтовых, прокси и конфликтующих заголовков."""
    return is_loopback_ip(peer_host) and not _has_forbidden_security_headers(headers)


def step_token_bucket(
    state: dict[str, float],
    now_ts: float,
    rate_per_s: float = 10.0,
    burst: float = 20.0,
) -> bool:
    """Расходует токен корзины вызывающей стороны; возвращает разрешение."""
    bad_cfg = not all(map(math.isfinite, (now_ts, rate_per_s, burst)))
    if bad_cfg or rate_per_s < 0.0 or burst < 1.0:
        raise ValueError("token bucket requires finite rate_per_s >= 0 and burst >= 1")
    tokens = float(state.get("tokens", burst))
    last_ts = float(state.get("last_ts", now_ts))
    elapsed = max(0.0, float(now_ts) - last_ts)
    tokens = min(float(burst), tokens + elapsed * float(rate_per_s))
    allowed = tokens >= 1.0
    state["tokens"] = tokens - 1.0 if allowed else tokens
    state["last_ts"] = float(now_ts)
    return allowed


def _numeric_or_zero(v: object, default: float) -> int | float:
    return v if type(v) is int or (type(v) is float and math.isfinite(v)) else default


def _project_counts(
    source: Mapping[str, object], keys: tuple[str, ...], float_key: str
) -> dict[str, int | float]:
    defaults: dict[str, int | float] = {float_key: 0.0}
    return {
        key: _numeric_or_zero(source.get(key), defaults.get(key, 0)) for key in keys
    }


def _project_rotation(source: Mapping[str, object]) -> dict[str, bool | int | float]:
    out: dict[str, bool | int | float] = {}
    for key, v in source.items():
        if any(map(key.lower().__contains__, _ROTATION_KEY_BLOCKLIST)):
            continue
        if isinstance(v, int) or (isinstance(v, float) and math.isfinite(v)):
            out[key] = v
    return out


def parse_observability_schema_version(raw_path: str) -> str | None:
    """Разрешает только одну явно поддерживаемую версию без понижения."""
    try:
        query = parse_qs(urlsplit(raw_path).query, keep_blank_values=True)
    except ValueError:
        return None
    versions = query.get("schema_version", [OBSERVABILITY_SCHEMA_VERSION])
    if len(versions) != 1:
        return None
    return {"1": "1.0", "1.0": "1.0", "2": "2", "2.0": "2"}.get(versions[0])


def _safe_health_value(value: object) -> bool:
    """Допускает только конечные скаляры и короткие строки без путей и URL."""
    if type(value) in (bool, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return (len(value) <= 128 and (not value or value.isprintable())
                and not value.startswith(("/", "~/", "file://", "\\"))
                and ":/" not in value)
    return False


def _project_health_fields(fields: object) -> dict[str, object]:
    """Фильтрует диагностические поля по именам и безопасным значениям."""
    if not isinstance(fields, Mapping):
        return {}
    source = cast("Mapping[object, object]", fields)
    return {
        key: value for key, value in source.items()
        if isinstance(key, str)
        and not any(map(key.lower().__contains__, _HEALTH_KEY_BLOCKLIST))
        and _safe_health_value(value)
    }


def project_adapter_health_details(adapters: AdapterHealth | None) -> dict[str, dict[str, object]]:
    """Строит безопасные снимки готовности без обращения к адаптерам."""
    result: dict[str, dict[str, object]] = {}
    for name, details in (adapters or {}).items():
        if isinstance(details, HealthDetails):
            ready, active, fields = details.ready, details.active_count, details.fields
        else:
            ready, active, fields = details.get("ready"), details.get("active_count"), details.get("fields")
        result[name] = {
            "ready": ready if type(ready) is bool else False,
            "active_count": active if type(active) is int else 0,
            "fields": _project_health_fields(fields),
        }
    return result


def project_observability_payload(
    admission: Mapping[str, object],
    p12_pgid: Mapping[str, object],
    p13_rotation: Mapping[str, object],
    service: str = "hub",
    **options: Unpack[ObservabilityPayloadOptions],
) -> dict[str, object]:
    """Сохраняет пять ключей V1 и добавляет безопасные адаптеры только в V2."""
    version = options.get("schema_version", OBSERVABILITY_SCHEMA_VERSION)
    if version not in (OBSERVABILITY_SCHEMA_VERSION, OBSERVABILITY_SCHEMA_VERSION_V2):
        raise ValueError("unsupported_schema_version")
    payload: dict[str, object] = {
        "schema_version": version,
        "service": service,
        "admission": _project_counts(
            admission, ADMISSION_ALLOWLIST_KEYS, "max_idle_age_s"
        ),
        "p12_pgid": _project_counts(p12_pgid, P12_PGID_ALLOWLIST_KEYS, ""),
        "p13_rotation": _project_rotation(p13_rotation),
    }
    if version == OBSERVABILITY_SCHEMA_VERSION_V2:
        payload["adapters"] = project_adapter_health_details(options.get("adapters"))
    return payload
