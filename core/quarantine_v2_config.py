"""Конфигурация env и классификация ошибок моста для quarantine-machine v2."""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from core.quarantine_machine.config import VALID_MODES, QuarantineConfig

_LOGGER = logging.getLogger(__name__)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_QUOTA_429_RE = re.compile(r"(?:^|[^a-z0-9_:])429(?:$|[^a-z0-9_])")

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


def _build_quarantine_config(env: Mapping[str, str]) -> QuarantineConfig:
    base = QuarantineConfig()
    raw_mode = env.get("BRIDGE_QUARANTINE_V2_MODE", base.MODE).strip().lower()
    mode = raw_mode if raw_mode in VALID_MODES else base.MODE
    if raw_mode and raw_mode not in VALID_MODES:
        _LOGGER.warning("Invalid BRIDGE_QUARANTINE_V2_MODE=%r; using %s", raw_mode[:32], base.MODE)
    backoff_base = _env_int(env, "BRIDGE_QUARANTINE_V2_BACKOFF_BASE_S", base.BACKOFF_BASE_SECONDS)
    backoff_cap = max(
        backoff_base,
        _env_int(env, "BRIDGE_QUARANTINE_V2_BACKOFF_CAP_S", base.BACKOFF_CAP_SECONDS),
    )
    return QuarantineConfig(
        STORM_N=_env_int(env, "BRIDGE_QUARANTINE_V2_STORM_N", base.STORM_N),
        STORM_WINDOW_SECONDS=_env_int(
            env, "BRIDGE_QUARANTINE_V2_STORM_WINDOW_S", base.STORM_WINDOW_SECONDS
        ),
        SPARSE_M=_env_int(env, "BRIDGE_QUARANTINE_V2_SPARSE_M", base.SPARSE_M),
        SPARSE_WINDOW_SECONDS=_env_int(
            env, "BRIDGE_QUARANTINE_V2_SPARSE_WINDOW_S", base.SPARSE_WINDOW_SECONDS
        ),
        LANDING_DELAY_SECONDS=_env_int(
            env, "BRIDGE_QUARANTINE_V2_LANDING_DELAY_S", base.LANDING_DELAY_SECONDS
        ),
        BACKOFF_BASE_SECONDS=backoff_base,
        BACKOFF_CAP_SECONDS=backoff_cap,
        TICK_STALE_SECONDS=_env_int(
            env, "BRIDGE_QUARANTINE_V2_TICK_STALE_S", base.TICK_STALE_SECONDS
        ),
        MODE=mode,
    )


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
        )
