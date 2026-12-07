"""Конфигурация env и классификация ошибок моста для quarantine-machine v2."""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import cast

from core.local_backpressure import is_local_backpressure_reason
from core.quarantine_machine.config import VALID_MODES, QuarantineConfig

_LOGGER = logging.getLogger(__name__)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_QUOTA_429_RE = re.compile(r"(?:^|[^a-z0-9_:])429(?:$|[^a-z0-9_])")
_ENV_PREFIX = "BRIDGE_QUARANTINE_V2_"
_CONFIG_ENV_FIELDS: tuple[tuple[str, str], ...] = (
    ("STORM_N", "STORM_N"),
    ("STORM_WINDOW_SECONDS", "STORM_WINDOW_S"),
    ("SPARSE_M", "SPARSE_M"),
    ("SPARSE_WINDOW_SECONDS", "SPARSE_WINDOW_S"),
    ("LANDING_DELAY_SECONDS", "LANDING_DELAY_S"),
    ("BACKOFF_BASE_SECONDS", "BACKOFF_BASE_S"),
    ("BACKOFF_CAP_SECONDS", "BACKOFF_CAP_S"),
    ("PROBE_LOCK_SECONDS", "PROBE_LOCK_S"),
    ("PROBE_RETRY_AFTER_FLOOR_SECONDS", "PROBE_RETRY_AFTER_FLOOR_S"),
    ("MAX_PROBE_ATTEMPTS", "MAX_PROBE_ATTEMPTS"),
    ("MAX_PROBE_EXTENSIONS", "MAX_PROBE_EXTENSIONS"),
    ("PROBE_WINDOW_SECONDS", "PROBE_WINDOW_S"),
    ("HEALTHY_STREAK_REQUIRED", "HEALTHY_STREAK_REQUIRED"),
    ("QUOTA_RESET_MIN_SECONDS", "QUOTA_RESET_MIN_S"),
    ("QUOTA_RESET_MAX_SECONDS", "QUOTA_RESET_MAX_S"),
    ("GC_THRESHOLD_SECONDS", "GC_THRESHOLD_S"),
    ("LEGACY_TTL_SECONDS", "LEGACY_TTL_S"),
    ("TICK_STALE_SECONDS", "TICK_STALE_S"),
)

_REASON_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str] | None], ...] = (
    ("MANUAL_SWITCH", ("manual_switch",), None),
    ("CLIENT_CANCEL", ("client_gone", "client_cancel", "cancelled", "canceled"), None),
    (
        "QUOTA",
        (
            "http_429", "rate_limit", "rate limit", "quota", "out of usage",
            "limit_blocked", "usage_limit", "too many requests", "503 no available accounts",
        ),
        _QUOTA_429_RE,
    ),
    (
        "TRANSPORT",
        (
            "http_502", "http_504", "502 bad gateway", "504 gateway timeout",
            "bad gateway", "gateway timeout", "connect timeout", "connection timeout",
            "connection refused", "connectionrefused", "connect_error", "network_error",
            "broken pipe", "connection reset", "connectionreset", "econnreset",
            "econnrefused", "transport",
        ),
        None,
    ),
    (
        "ROUTE",
        (
            "stream_error", "rc_non_zero", "startup timeout", "startup_timeout",
            "startup_fail", "startup_error", "startup", "http_500", "http_503",
            "http_401", "http_403", "auth_error", "backend_error", "adapter_error",
            "route_error", "spawn", "crash",
        ),
        None,
    ),
    ("LATENCY_ONLY", ("upstream_timeout", "latency_only", "read_timeout", "step_timeout", "timeout"), None),
)


def is_v2_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Включает движок quarantine-machine v2 только при явном BRIDGE_QUARANTINE_V2_ENABLED."""
    env = os.environ if environ is None else environ
    return env.get("BRIDGE_QUARANTINE_V2_ENABLED", "").strip().lower() in _TRUE_VALUES


def classify_bridge_reason(error_reason: str | None) -> str:
    """Сопоставляет строку ошибки моста с каноническим классом события v2 (от специфичных к общим)."""
    lower = error_reason.strip().lower() if isinstance(error_reason, str) else ""
    if not lower:
        return "UNKNOWN"
    if is_local_backpressure_reason(lower):
        return "LOCAL_BACKPRESSURE"
    for klass, tokens, pattern in _REASON_RULES:
        if any(tok in lower for tok in tokens) or (pattern is not None and pattern.search(lower)):
            return klass
    return "UNKNOWN"


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        if val >= minimum:
            return val
    except (ValueError, OverflowError):
        pass
    _LOGGER.warning("Invalid %s=%r; using %d", name, raw[:64], default)
    return default


def _env_float(env: Mapping[str, str], name: str, default: float, minimum: float = 0.1) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if math.isfinite(val) and val >= minimum:
            return val
    except (ValueError, OverflowError):
        pass
    _LOGGER.warning("Invalid %s=%r; using %s", name, raw[:64], default)
    return default


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    _LOGGER.warning("Invalid %s=%r; using %s", name, raw[:64], default)
    return default


def _quarantine_numeric_values(env: Mapping[str, str]) -> dict[str, int]:
    base = QuarantineConfig()
    return {
        field: _env_int(
            env, _ENV_PREFIX + suffix, cast(int, object.__getattribute__(base, field))
        )
        for field, suffix in _CONFIG_ENV_FIELDS
    }


def _build_quarantine_config(env: Mapping[str, str]) -> QuarantineConfig:
    base = QuarantineConfig()
    values = _quarantine_numeric_values(env)
    fail_open = _env_bool(
        env, _ENV_PREFIX + "PROBE_IDLE_FAIL_OPEN", base.PROBE_IDLE_FAIL_OPEN
    )
    raw_mode = env.get(_ENV_PREFIX + "MODE", base.MODE).strip().lower()
    mode = raw_mode if raw_mode in VALID_MODES else base.MODE
    if raw_mode and raw_mode not in VALID_MODES:
        _LOGGER.warning("Invalid BRIDGE_QUARANTINE_V2_MODE=%r; using %s", raw_mode[:32], base.MODE)
    quota_min = values["QUOTA_RESET_MIN_SECONDS"]
    quota_max = values["QUOTA_RESET_MAX_SECONDS"]
    values["QUOTA_RESET_MIN_SECONDS"] = min(quota_min, quota_max)
    values["QUOTA_RESET_MAX_SECONDS"] = max(quota_min, quota_max)
    values["BACKOFF_CAP_SECONDS"] = max(
        values["BACKOFF_BASE_SECONDS"], values["BACKOFF_CAP_SECONDS"]
    )
    return QuarantineConfig(
        **values, PROBE_IDLE_FAIL_OPEN=fail_open, MODE=mode
    )


def quarantine_mode_source(env: Mapping[str, str]) -> str:
    """Описывает источник эффективного режима до in-memory set_mode."""
    raw_mode = env.get(_ENV_PREFIX + "MODE", "").strip()
    if not raw_mode:
        return "default"
    return "env" if raw_mode.lower() in VALID_MODES else "default"


def _valid_int_env(env: Mapping[str, str], name: str) -> bool:
    try:
        return int(env.get(name, "").strip()) >= 1
    except (ValueError, OverflowError):
        return False


def quarantine_config_sources(env: Mapping[str, str]) -> dict[str, str]:
    """Возвращает источник каждого поля QuarantineConfig без раскрытия env-секретов."""
    out = {
        field: "env" if _valid_int_env(env, _ENV_PREFIX + suffix) else "default"
        for field, suffix in _CONFIG_ENV_FIELDS
    }
    raw_open = env.get(_ENV_PREFIX + "PROBE_IDLE_FAIL_OPEN", "").strip().lower()
    out["PROBE_IDLE_FAIL_OPEN"] = "env" if raw_open in _TRUE_VALUES | _FALSE_VALUES else "default"
    out["MODE"] = quarantine_mode_source(env)
    return out


@dataclass(frozen=True)
class QuarantineV2Settings:
    """Полностью конфигурируемые через env параметры интеграции v2."""

    state_dir: Path
    hard_exclude_path: Path
    model_notes_path: Path | None
    default_transport: str
    tick_interval_s: float
    gc_interval_s: float
    cfg: QuarantineConfig
    mode_source: str = "default"
    config_sources: Mapping[str, str] = MappingProxyType({
        field.name: "default" for field in fields(QuarantineConfig)
    })

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> QuarantineV2Settings:
        env = os.environ if environ is None else environ
        raw_state = env.get("BRIDGE_QUARANTINE_V2_STATE_DIR", "").strip()
        state_dir = Path(raw_state or "~/.config/cli-agent-bridge/quarantine-v2").expanduser()
        raw_he = env.get("BRIDGE_QUARANTINE_V2_HARD_EXCLUDE_PATH", "").strip()
        he_path = Path(raw_he).expanduser() if raw_he else state_dir / "hard-exclude.json"
        raw_notes = env.get("BRIDGE_QUARANTINE_V2_MODEL_NOTES_PATH", "").strip()
        notes_path = Path(raw_notes).expanduser() if raw_notes else None
        raw_tr = env.get("BRIDGE_QUARANTINE_V2_DEFAULT_TRANSPORT", "bridge").strip()
        default_tr = raw_tr if raw_tr and "|" not in raw_tr and "*" not in raw_tr else "bridge"
        return cls(
            state_dir=state_dir,
            hard_exclude_path=he_path,
            model_notes_path=notes_path,
            default_transport=default_tr,
            tick_interval_s=_env_float(env, "BRIDGE_QUARANTINE_V2_TICK_INTERVAL_S", 30.0, 1.0),
            gc_interval_s=_env_float(env, "BRIDGE_QUARANTINE_V2_GC_INTERVAL_S", 300.0, 10.0),
            cfg=_build_quarantine_config(env),
            mode_source=quarantine_mode_source(env),
            config_sources=quarantine_config_sources(env),
        )
