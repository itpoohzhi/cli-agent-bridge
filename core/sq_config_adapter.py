"""Динамические настройки карантина с сохранением последнего валидного снимка."""
from __future__ import annotations

import json
import os
import time
from threading import RLock
from typing import cast

from core.runtime_env import ConfigSnapshotError, read_config_snapshot
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_types import ConfigSnapshot

# Ordered aliases: long JSON, short JSON, field JSON, nested JSON, then env.
_ALIASES: dict[str, tuple[str, ...]] = {
    "enabled": ("BRIDGE_SLIDING_QUARANTINE_ENABLED", "BRIDGE_SQ_ENABLED"),
    "single_route_protection_enabled": (
        "BRIDGE_SLIDING_QUARANTINE_SINGLE_ROUTE_PROTECTION_ENABLED",
        "BRIDGE_SQ_SINGLE_ROUTE_PROTECTION_ENABLED",
    ),
    "window_s": ("BRIDGE_SLIDING_QUARANTINE_WINDOW_S", "BRIDGE_SQ_WINDOW_S"),
    "error_rate_threshold": (
        "BRIDGE_SLIDING_QUARANTINE_ERROR_RATE_THRESHOLD",
        "BRIDGE_SQ_ERROR_RATE_THRESHOLD",
    ),
    "min_samples": ("BRIDGE_SLIDING_QUARANTINE_MIN_SAMPLES", "BRIDGE_SQ_MIN_SAMPLES"),
    "failure_threshold": (
        "BRIDGE_SLIDING_QUARANTINE_FAIL_THRESHOLD",
        "BRIDGE_SQ_FAILURE_THRESHOLD",
    ),
    "quarantine_ttl_s": (
        "BRIDGE_SLIDING_QUARANTINE_TTL_S",
        "BRIDGE_SQ_QUARANTINE_TTL_S",
    ),
    "probe_interval_s": (
        "BRIDGE_SLIDING_QUARANTINE_PROBE_INTERVAL_S",
        "BRIDGE_SQ_PROBE_INTERVAL_S",
    ),
    "probe_deadline_s": ("BRIDGE_SQ_PROBE_DEADLINE_S",),
    "probe_cleanup_s": ("BRIDGE_SQ_PROBE_CLEANUP_S",),
    "max_concurrent_probes": ("BRIDGE_SQ_MAX_CONCURRENT_PROBES",),
    "max_probe_intents": ("BRIDGE_SQ_MAX_PROBE_INTENTS",),
    "queue_timeout_s": ("BRIDGE_SQ_QUEUE_TIMEOUT_S",),
    "max_pairs": ("BRIDGE_SQ_MAX_PAIRS",),
    "max_window_samples": ("BRIDGE_SQ_MAX_WINDOW_SAMPLES",),
    "tick_interval_s": ("BRIDGE_SQ_TICK_INTERVAL_S",),
    "checkpoint_flush_interval_s": ("BRIDGE_SQ_CHECKPOINT_FLUSH_INTERVAL_S",),
    "probe_max_tokens": ("BRIDGE_SQ_PROBE_MAX_TOKENS",),
    "probe_response_max_bytes": ("BRIDGE_SQ_PROBE_RESPONSE_MAX_BYTES",),
    "checkpoint_max_bytes": ("BRIDGE_SQ_CHECKPOINT_MAX_BYTES",),
    "file_lock_timeout_s": ("BRIDGE_SQ_FILE_LOCK_TIMEOUT_S",),
    "file_lock_poll_s": ("BRIDGE_SQ_FILE_LOCK_POLL_S",),
    "ticker_join_timeout_s": ("BRIDGE_SQ_TICKER_JOIN_TIMEOUT_S",),
    "respect_quota_signal": (
        "BRIDGE_SLIDING_QUARANTINE_RESPECT_QUOTA_SIGNAL",
        "BRIDGE_SQ_RESPECT_QUOTA_SIGNAL",
    ),
    "quota_ceiling_max_s": (
        "BRIDGE_SLIDING_QUARANTINE_QUOTA_CEILING_MAX_S",
        "BRIDGE_SQ_QUOTA_CEILING_MAX_S",
    ),
}
_TRUE = frozenset(("1", "true", "yes", "on"))
_FALSE = frozenset(("0", "false", "no", "off"))

def _env_value(name: str, raw: str) -> object:
    """Преобразует только строки окружения, сохраняя строгие типы JSON."""
    if name in ("enabled", "single_route_protection_enabled", "respect_quota_signal"):
        value = raw.strip().lower()
        if value not in _TRUE | _FALSE:
            raise PolicyValidationError(f"{name}: требуется логическое значение")
        return value in _TRUE
    return cast(object, json.loads(raw))

def _overrides(data: dict[str, object]) -> dict[str, object]:
    """Выбирает единственное значение поля без fallback при ошибке победителя."""
    nested = data.get("sliding_quarantine", {})
    if not isinstance(nested, dict):
        raise PolicyValidationError("sliding_quarantine: требуется объект")
    values = dict(cast(dict[str, object], nested))
    unknown = values.keys() - _ALIASES.keys()
    if unknown:
        raise PolicyValidationError(f"Неизвестные параметры: {sorted(unknown)!r}")
    environment = dict(os.environ)
    for key, aliases in _ALIASES.items():
        for json_key in (*aliases, key):
            if json_key in data:
                values[key] = data[json_key]
                break
        else:
            if key not in values:
                for env_key in aliases:
                    if env_key in environment:
                        values[key] = _env_value(key, environment[env_key])
                        break
    return values

class SlidingQuarantineConfigAdapter:
    """Читает общий stat-кэш с TTL 0,5 с; ошибки не заменяют валидную политику."""

    def __init__(self, stat_ttl_s: float = 0.5) -> None:
        """Начинает с выключенной политики независимо от доступности файла."""
        if not 0 <= stat_ttl_s <= 0.5:
            raise ValueError("stat_ttl_s: требуется значение от 0 до 0,5")
        self._stat_ttl_s = stat_ttl_s
        self._checked_at: float | None = None
        self._last_valid = validate_policy_config()
        self._seen_paths: set[str] = set()
        self._lock = RLock()

    def current(self, now_s: float | None = None) -> ConfigSnapshot:
        """Возвращает строгий снимок; локальный TTL-кэш использует монотонные часы."""
        path = os.environ.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser(
            "~/.config/cli-agent-bridge/dynamic_config.json"
        )
        with self._lock:
            now = time.monotonic() if now_s is None else now_s
            if (
                self._checked_at is not None
                and 0 <= now - self._checked_at < self._stat_ttl_s
            ):
                return self._last_valid
            self._checked_at = now
            try:
                data = read_config_snapshot(path)
                if data is None:
                    self._check_missing(path)
                    data = {}
                else:
                    self._seen_paths.add(path)
                candidate = validate_policy_config(
                    _overrides(cast(dict[str, object], data))
                )
            except (ConfigSnapshotError, OSError, ValueError, TypeError, OverflowError):
                return self._last_valid
            self._last_valid = candidate
            return candidate

    def _check_missing(self, path: str) -> None:
        """Отличает отсутствие первоначального файла от недоступности и удаления."""
        try:
            os.stat(path)
        except FileNotFoundError:
            if path in self._seen_paths:
                raise ConfigSnapshotError(path) from None
        else:
            raise ConfigSnapshotError(path)

    def is_enabled(self, now_s: float | None = None) -> bool:
        """Проверяет флаг без ослабления строгой валидации остальных настроек."""
        return self.current(now_s).enabled
