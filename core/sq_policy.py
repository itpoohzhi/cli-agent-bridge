"""Чистая строгая валидация настроек скользящего карантина."""

from collections.abc import Mapping
from math import isfinite

from core.sq_types import ConfigSnapshot

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_QUARANTINE_TTL_S = 300.0
DEFAULT_PROBE_INTERVAL_S = 300.0
DEFAULT_ENABLED = False
DEFAULT_SINGLE_ROUTE_PROTECTION_ENABLED = False
DEFAULT_RESPECT_QUOTA_SIGNAL = True
DEFAULT_QUOTA_CEILING_MAX_S = 604800.0
# Выведено из измеренных квантилей проб (n=275):
# ceil(1.5 * 29.90s) = 45.0s > max 37.10s (запас +7.90s).
# Прежнее 5.0s < p50 5.10s вызывало >50% ложных обрывов; не хардкод под модель.
DEFAULT_PROBE_DEADLINE_S = 45.0
DEFAULT_PROBE_CLEANUP_S = 1.0
DEFAULT_MAX_CONCURRENT_PROBES = 8
DEFAULT_MAX_PROBE_INTENTS = 128
DEFAULT_QUEUE_TIMEOUT_S = 96.0
DEFAULT_MAX_PAIRS = 128
DEFAULT_WINDOW_S = 300.0
DEFAULT_ERROR_RATE_THRESHOLD = 0.25
DEFAULT_MIN_SAMPLES = 4
DEFAULT_MAX_WINDOW_SAMPLES = 512
DEFAULT_TICK_INTERVAL_S = 1.0
DEFAULT_CHECKPOINT_FLUSH_INTERVAL_S = 1.0
DEFAULT_PROBE_MAX_TOKENS = 1
DEFAULT_PROBE_RESPONSE_MAX_BYTES = 65536
DEFAULT_CHECKPOINT_MAX_BYTES = 8388608
DEFAULT_FILE_LOCK_TIMEOUT_S = 0.5
DEFAULT_FILE_LOCK_POLL_S = 0.02
DEFAULT_TICKER_JOIN_TIMEOUT_S = (
    DEFAULT_PROBE_DEADLINE_S + DEFAULT_PROBE_CLEANUP_S + DEFAULT_TICK_INTERVAL_S
)

_DEFAULTS: Mapping[str, object] = {
    "enabled": DEFAULT_ENABLED,
    "single_route_protection_enabled": DEFAULT_SINGLE_ROUTE_PROTECTION_ENABLED,
    "failure_threshold": DEFAULT_FAILURE_THRESHOLD,
    "quarantine_ttl_s": DEFAULT_QUARANTINE_TTL_S,
    "probe_interval_s": DEFAULT_PROBE_INTERVAL_S,
    "probe_deadline_s": DEFAULT_PROBE_DEADLINE_S,
    "probe_cleanup_s": DEFAULT_PROBE_CLEANUP_S,
    "max_concurrent_probes": DEFAULT_MAX_CONCURRENT_PROBES,
    "max_probe_intents": DEFAULT_MAX_PROBE_INTENTS,
    "queue_timeout_s": DEFAULT_QUEUE_TIMEOUT_S,
    "max_pairs": DEFAULT_MAX_PAIRS,
    "window_s": DEFAULT_WINDOW_S,
    "error_rate_threshold": DEFAULT_ERROR_RATE_THRESHOLD,
    "min_samples": DEFAULT_MIN_SAMPLES,
    "max_window_samples": DEFAULT_MAX_WINDOW_SAMPLES,
    "tick_interval_s": DEFAULT_TICK_INTERVAL_S,
    "checkpoint_flush_interval_s": DEFAULT_CHECKPOINT_FLUSH_INTERVAL_S,
    "probe_max_tokens": DEFAULT_PROBE_MAX_TOKENS,
    "probe_response_max_bytes": DEFAULT_PROBE_RESPONSE_MAX_BYTES,
    "checkpoint_max_bytes": DEFAULT_CHECKPOINT_MAX_BYTES,
    "file_lock_timeout_s": DEFAULT_FILE_LOCK_TIMEOUT_S,
    "file_lock_poll_s": DEFAULT_FILE_LOCK_POLL_S,
    "ticker_join_timeout_s": DEFAULT_TICKER_JOIN_TIMEOUT_S,
    "respect_quota_signal": DEFAULT_RESPECT_QUOTA_SIGNAL,
    "quota_ceiling_max_s": DEFAULT_QUOTA_CEILING_MAX_S,
}


class PolicyValidationError(ValueError):
    """Настройки политики нарушают типы или допустимые границы."""


def require_bool(value: object, name: str) -> bool:
    """Принимает только логическое значение без приведения типов."""
    if not isinstance(value, bool):
        raise PolicyValidationError(f"{name}: требуется bool")
    return value


def require_int(
    value: object,
    name: str,
    *,
    min_value: int = 1,
    max_value: int | None = None,
) -> int:
    """Принимает целое в заданных включительных границах, исключая bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyValidationError(f"{name}: требуется int, исключая bool")
    if value < min_value or (max_value is not None and value > max_value):
        raise PolicyValidationError(f"{name}: значение вне допустимых границ")
    return value


def require_float(
    value: object,
    name: str,
    *,
    min_value: float = 0.0,
    max_value: float | None = None,
) -> float:
    """Принимает конечное число в заданных включительных границах без bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyValidationError(f"{name}: требуется число, исключая bool")
    try:
        result = float(value)
    except OverflowError as exc:
        raise PolicyValidationError(f"{name}: число не представимо как float") from exc
    if not isfinite(result):
        raise PolicyValidationError(f"{name}: требуется конечное число")
    if result < min_value or (max_value is not None and result > max_value):
        raise PolicyValidationError(f"{name}: значение вне допустимых границ")
    return result


def _positive(value: object, name: str) -> float:
    """Проверяет строго положительную длительность."""
    result = require_float(value, name)
    if result <= 0.0:
        raise PolicyValidationError(f"{name}: требуется значение > 0")
    return result


def validate_policy_config(raw: Mapping[str, object] | None = None) -> ConfigSnapshot:
    """Применяет проверенные переопределения к значениям по умолчанию."""
    if raw is not None and not isinstance(raw, Mapping):
        raise PolicyValidationError("Настройки должны быть отображением")
    values = dict(_DEFAULTS)
    if raw is not None:
        for key, value in raw.items():
            if key not in _DEFAULTS:
                raise PolicyValidationError(f"Неизвестный параметр: {key!r}")
            values[key] = value
    probe_deadline = _positive(values["probe_deadline_s"], "probe_deadline_s")
    probe_cleanup = _positive(values["probe_cleanup_s"], "probe_cleanup_s")
    tick_interval = _positive(values["tick_interval_s"], "tick_interval_s")
    join_timeout = (
        raw["ticker_join_timeout_s"]
        if raw is not None and "ticker_join_timeout_s" in raw
        else probe_deadline + probe_cleanup + tick_interval
    )
    min_samples = require_int(values["min_samples"], "min_samples")
    max_samples = require_int(values["max_window_samples"], "max_window_samples")
    if max_samples < min_samples:
        raise PolicyValidationError("max_window_samples: требуется >= min_samples")
    return ConfigSnapshot(
        enabled=require_bool(values["enabled"], "enabled"),
        single_route_protection_enabled=require_bool(
            values["single_route_protection_enabled"], "single_route_protection_enabled"
        ),
        failure_threshold=require_int(values["failure_threshold"], "failure_threshold"),
        quarantine_ttl_s=require_float(values["quarantine_ttl_s"], "quarantine_ttl_s"),
        probe_interval_s=require_float(values["probe_interval_s"], "probe_interval_s"),
        probe_deadline_s=probe_deadline,
        probe_cleanup_s=probe_cleanup,
        max_concurrent_probes=require_int(
            values["max_concurrent_probes"], "max_concurrent_probes"
        ),
        max_probe_intents=require_int(values["max_probe_intents"], "max_probe_intents"),
        queue_timeout_s=require_float(values["queue_timeout_s"], "queue_timeout_s"),
        max_pairs=require_int(values["max_pairs"], "max_pairs"),
        window_s=_positive(values["window_s"], "window_s"),
        error_rate_threshold=require_float(
            values["error_rate_threshold"], "error_rate_threshold", max_value=1.0
        ),
        min_samples=min_samples,
        max_window_samples=max_samples,
        tick_interval_s=tick_interval,
        checkpoint_flush_interval_s=_positive(
            values["checkpoint_flush_interval_s"], "checkpoint_flush_interval_s"
        ),
        probe_max_tokens=require_int(values["probe_max_tokens"], "probe_max_tokens"),
        probe_response_max_bytes=require_int(
            values["probe_response_max_bytes"], "probe_response_max_bytes"
        ),
        checkpoint_max_bytes=require_int(
            values["checkpoint_max_bytes"], "checkpoint_max_bytes"
        ),
        file_lock_timeout_s=_positive(
            values["file_lock_timeout_s"], "file_lock_timeout_s"
        ),
        file_lock_poll_s=_positive(values["file_lock_poll_s"], "file_lock_poll_s"),
        ticker_join_timeout_s=_positive(join_timeout, "ticker_join_timeout_s"),
        respect_quota_signal=require_bool(
            values["respect_quota_signal"], "respect_quota_signal"
        ),
        quota_ceiling_max_s=_positive(
            values["quota_ceiling_max_s"], "quota_ceiling_max_s"
        ),
    )
