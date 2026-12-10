"""Чистая строгая валидация настроек скользящего карантина."""

from collections.abc import Mapping
from math import isfinite

from core.sq_types import ConfigSnapshot

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_QUARANTINE_TTL_S = 300.0
DEFAULT_PROBE_INTERVAL_S = 300.0
DEFAULT_ENABLED = False
DEFAULT_PROBE_DEADLINE_S = 5.0
DEFAULT_PROBE_CLEANUP_S = 1.0
DEFAULT_MAX_CONCURRENT_PROBES = 8
DEFAULT_MAX_PROBE_INTENTS = 128
DEFAULT_QUEUE_TIMEOUT_S = 96.0
DEFAULT_MAX_PAIRS = 128

_DEFAULTS: Mapping[str, object] = {
    "enabled": DEFAULT_ENABLED,
    "failure_threshold": DEFAULT_FAILURE_THRESHOLD,
    "quarantine_ttl_s": DEFAULT_QUARANTINE_TTL_S,
    "probe_interval_s": DEFAULT_PROBE_INTERVAL_S,
    "probe_deadline_s": DEFAULT_PROBE_DEADLINE_S,
    "probe_cleanup_s": DEFAULT_PROBE_CLEANUP_S,
    "max_concurrent_probes": DEFAULT_MAX_CONCURRENT_PROBES,
    "max_probe_intents": DEFAULT_MAX_PROBE_INTENTS,
    "queue_timeout_s": DEFAULT_QUEUE_TIMEOUT_S,
    "max_pairs": DEFAULT_MAX_PAIRS,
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
    return ConfigSnapshot(
        enabled=require_bool(values["enabled"], "enabled"),
        failure_threshold=require_int(values["failure_threshold"], "failure_threshold"),
        quarantine_ttl_s=require_float(values["quarantine_ttl_s"], "quarantine_ttl_s"),
        probe_interval_s=require_float(values["probe_interval_s"], "probe_interval_s"),
        probe_deadline_s=require_float(values["probe_deadline_s"], "probe_deadline_s"),
        probe_cleanup_s=require_float(values["probe_cleanup_s"], "probe_cleanup_s"),
        max_concurrent_probes=require_int(
            values["max_concurrent_probes"], "max_concurrent_probes"
        ),
        max_probe_intents=require_int(values["max_probe_intents"], "max_probe_intents"),
        queue_timeout_s=require_float(values["queue_timeout_s"], "queue_timeout_s"),
        max_pairs=require_int(values["max_pairs"], "max_pairs"),
    )
