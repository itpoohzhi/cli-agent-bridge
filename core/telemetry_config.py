"""Stateless runtime-конфигурация конвейера телеметрии (без кэширования)."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import final

from core.runtime_env import flag_enabled
from core.telemetry_contracts import TelemetryBackendKind

__all__ = (
    "DEFAULT_HASH_RETENTION_MAX",
    "DEFAULT_OVERFLOW_POLICY",
    "DEFAULT_RECOVERY_TAIL_LIMIT",
    "DEFAULT_SESSIONS_DIR",
    "DEFAULT_SESSION_INDEX_DB",
    "DEFAULT_SESSION_INDEX_FILENAME",
    "DEFAULT_SESSION_INDEX_INTERVAL_S",
    "ENV_DB_BACKEND",
    "ENV_HASH_RETENTION_MAX",
    "ENV_MASTER_ENABLED",
    "ENV_OVERFLOW_POLICY",
    "ENV_PER_SINK_ACK_ENABLED",
    "ENV_QUALITY_GUARDS_ENABLED",
    "ENV_RECOVERY_TAIL_LIMIT",
    "ENV_SESSIONS_DIR",
    "ENV_SESSION_INDEX_DB",
    "ENV_SESSION_INDEX_ENABLED",
    "ENV_SESSION_INDEX_INTERVAL_S",
    "MIN_HASH_RETENTION_MAX",
    "MIN_RECOVERY_TAIL_LIMIT",
    "MIN_SESSION_INDEX_INTERVAL_S",
    "OVERFLOW_POLICY_BACKOFF",
    "OVERFLOW_POLICY_DROP_AND_LOG",
    "TelemetryRuntimeConfig",
    "resolve_runtime_config",
    "resolve_session_index_db_path",
)

ENV_MASTER_ENABLED = "BRIDGE_TELEMETRY_BRIDGES"
ENV_DB_BACKEND = "BRIDGE_TELEMETRY_DB_BACKEND"
ENV_PER_SINK_ACK_ENABLED = "BRIDGE_TELEMETRY_PER_SINK_ACK_ENABLED"
ENV_QUALITY_GUARDS_ENABLED = "BRIDGE_TELEMETRY_QUALITY_GUARDS_ENABLED"
ENV_SESSION_INDEX_ENABLED = "BRIDGE_TELEMETRY_SESSION_INDEX_ENABLED"
ENV_OVERFLOW_POLICY = "BRIDGE_TELEMETRY_SINK_OVERFLOW_POLICY"
ENV_SESSIONS_DIR = "BRIDGE_TELEMETRY_SESSIONS_DIR"
ENV_SESSION_INDEX_DB = "BRIDGE_TELEMETRY_SESSION_INDEX_DB"
ENV_SESSION_INDEX_INTERVAL_S = "BRIDGE_TELEMETRY_SESSION_INDEX_INTERVAL_S"
ENV_HASH_RETENTION_MAX = "BRIDGE_TELEMETRY_HASH_RETENTION_MAX"
ENV_RECOVERY_TAIL_LIMIT = "BRIDGE_TELEMETRY_RECOVERY_TAIL_LIMIT"

OVERFLOW_POLICY_DROP_AND_LOG = "drop_and_log"
OVERFLOW_POLICY_BACKOFF = "backoff"
DEFAULT_OVERFLOW_POLICY = OVERFLOW_POLICY_DROP_AND_LOG
DEFAULT_SESSIONS_DIR = "~/.dsh/sessions"
DEFAULT_SESSION_INDEX_DB = ""
DEFAULT_SESSION_INDEX_FILENAME = "session_index.sqlite3"
DEFAULT_SESSION_INDEX_INTERVAL_S = 30.0
MIN_SESSION_INDEX_INTERVAL_S = 1.0
DEFAULT_HASH_RETENTION_MAX = 100000
MIN_HASH_RETENTION_MAX = 100
DEFAULT_RECOVERY_TAIL_LIMIT = 100
MIN_RECOVERY_TAIL_LIMIT = 1

_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_VALID_OVERFLOW_POLICIES: frozenset[str] = frozenset(
    {OVERFLOW_POLICY_DROP_AND_LOG, OVERFLOW_POLICY_BACKOFF}
)
_DEFAULT_TELEMETRY_DIR = "~/.dsh/telemetry"
_WARNING_SNIPPET_LIMIT = 64


@final
@dataclass(frozen=True, slots=True)
class TelemetryRuntimeConfig:
    """Неизменяемая runtime-конфигурация конвейера телеметрии."""

    master_enabled: bool = False
    db_backend: TelemetryBackendKind = TelemetryBackendKind.AUTO
    backend_config_warning: str = ""
    per_sink_ack_enabled: bool = False
    quality_guards_enabled: bool = False
    session_index_enabled: bool = False
    overflow_policy: str = DEFAULT_OVERFLOW_POLICY
    sessions_dir: str = DEFAULT_SESSIONS_DIR
    session_index_db_path: str = DEFAULT_SESSION_INDEX_DB
    session_index_interval_s: float = DEFAULT_SESSION_INDEX_INTERVAL_S
    hash_retention_max_rows: int = DEFAULT_HASH_RETENTION_MAX
    recovery_tail_limit: int = DEFAULT_RECOVERY_TAIL_LIMIT


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    return default


def _resolve_flag(name: str, env: Mapping[str, str] | None) -> bool:
    if env is None:
        return flag_enabled(name)
    return _parse_bool(env.get(name), default=False)


def _parse_backend(raw: str | None) -> tuple[TelemetryBackendKind, str]:
    if raw is None:
        return TelemetryBackendKind.AUTO, ""
    cleaned = raw.strip()
    if not cleaned:
        return TelemetryBackendKind.AUTO, ""
    try:
        return TelemetryBackendKind(cleaned.lower()), ""
    except ValueError:
        snippet = cleaned[:_WARNING_SNIPPET_LIMIT]
        warning = (
            f"invalid {ENV_DB_BACKEND}={snippet!r}; "
            f"falling back to {TelemetryBackendKind.AUTO.value!r}"
        )
        return TelemetryBackendKind.AUTO, warning


def _parse_overflow_policy(raw: str | None) -> str:
    if raw is None:
        return DEFAULT_OVERFLOW_POLICY
    normalized = raw.strip().lower()
    if normalized in _VALID_OVERFLOW_POLICIES:
        return normalized
    return DEFAULT_OVERFLOW_POLICY


def _parse_str(raw: str | None, default: str) -> str:
    if raw is None:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


def _parse_bounded_float(raw: str | None, default: float, min_value: float) -> float:
    if raw is None:
        return default
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        value = float(cleaned)
    except (ValueError, OverflowError):
        return default
    if not math.isfinite(value):
        return default
    return max(min_value, value)


def _parse_bounded_int(raw: str | None, default: int, min_value: int) -> int:
    if raw is None:
        return default
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        value = int(cleaned)
    except ValueError:
        return default
    return max(min_value, value)


def resolve_runtime_config(env: Mapping[str, str] | None = None) -> TelemetryRuntimeConfig:
    """Читает runtime-конфигурацию телеметрии без модульного кэша.

    При ``env is None`` флаги читаются через ``core.runtime_env.flag_enabled``,
    а остальные параметры — из ``os.environ`` на каждом вызове.
    При переданном ``env`` чтение полностью изолировано от ``os.environ`` и GigaRC.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    db_backend, backend_warning = _parse_backend(source.get(ENV_DB_BACKEND))
    return TelemetryRuntimeConfig(
        master_enabled=_resolve_flag(ENV_MASTER_ENABLED, env),
        db_backend=db_backend,
        backend_config_warning=backend_warning,
        per_sink_ack_enabled=_resolve_flag(ENV_PER_SINK_ACK_ENABLED, env),
        quality_guards_enabled=_resolve_flag(ENV_QUALITY_GUARDS_ENABLED, env),
        session_index_enabled=_resolve_flag(ENV_SESSION_INDEX_ENABLED, env),
        overflow_policy=_parse_overflow_policy(source.get(ENV_OVERFLOW_POLICY)),
        sessions_dir=_parse_str(source.get(ENV_SESSIONS_DIR), DEFAULT_SESSIONS_DIR),
        session_index_db_path=_parse_str(source.get(ENV_SESSION_INDEX_DB), DEFAULT_SESSION_INDEX_DB),
        session_index_interval_s=_parse_bounded_float(
            source.get(ENV_SESSION_INDEX_INTERVAL_S),
            DEFAULT_SESSION_INDEX_INTERVAL_S,
            MIN_SESSION_INDEX_INTERVAL_S,
        ),
        hash_retention_max_rows=_parse_bounded_int(
            source.get(ENV_HASH_RETENTION_MAX),
            DEFAULT_HASH_RETENTION_MAX,
            MIN_HASH_RETENTION_MAX,
        ),
        recovery_tail_limit=_parse_bounded_int(
            source.get(ENV_RECOVERY_TAIL_LIMIT),
            DEFAULT_RECOVERY_TAIL_LIMIT,
            MIN_RECOVERY_TAIL_LIMIT,
        ),
    )


def resolve_session_index_db_path(cfg: TelemetryRuntimeConfig, main_db_path: str) -> str:
    """Резолвит путь к БД индекса сессий: явный или ``session_index.sqlite3`` рядом с ``main_db_path``."""
    explicit = cfg.session_index_db_path.strip()
    if explicit:
        return os.path.expanduser(explicit)
    clean_main = main_db_path.strip()
    if not clean_main:
        return os.path.expanduser(os.path.join(_DEFAULT_TELEMETRY_DIR, DEFAULT_SESSION_INDEX_FILENAME))
    parent_dir = os.path.dirname(os.path.expanduser(clean_main))
    if not parent_dir:
        return DEFAULT_SESSION_INDEX_FILENAME
    return os.path.join(parent_dir, DEFAULT_SESSION_INDEX_FILENAME)
