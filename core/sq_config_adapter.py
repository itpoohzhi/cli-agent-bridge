"""Динамические настройки карантина с сохранением последнего валидного снимка."""

import json
import os
import time
from dataclasses import asdict
from threading import RLock
from typing import cast

from core.runtime_env import ConfigSnapshotError, read_config_snapshot
from core.sq_policy import PolicyValidationError, validate_policy_config
from core.sq_types import ConfigSnapshot

_ENABLED = "BRIDGE_SLIDING_QUARANTINE_ENABLED"
_TRUE = frozenset(("1", "true", "yes", "on"))
_FALSE = frozenset(("0", "false", "no", "off"))


def _env_value(name: str, raw: str) -> object:
    """Преобразует только строки окружения, сохраняя строгие типы JSON."""
    if name == "enabled":
        value = raw.strip().lower()
        if value not in _TRUE | _FALSE:
            raise PolicyValidationError("enabled: требуется логическое значение")
        return value in _TRUE
    return cast(object, json.loads(raw))


def _overrides(data: dict[str, object]) -> dict[str, object]:
    """Совмещает окружение, короткие JSON-ключи и полные имена переменных."""
    nested = data.get("sliding_quarantine", {})
    if not isinstance(nested, dict):
        raise PolicyValidationError("sliding_quarantine: требуется объект")
    values = dict(cast(dict[str, object], nested))
    for key in asdict(validate_policy_config()):
        env_key = _ENABLED if key == "enabled" else f"BRIDGE_SQ_{key.upper()}"
        if env_key in data:
            values[key] = data[env_key]
        elif key in data:
            values[key] = data[key]
        elif key not in values and env_key in os.environ:
            values[key] = _env_value(key, os.environ[env_key])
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
        """Возвращает строгий снимок; общий файловый кэш использует монотонные часы."""
        path = os.environ.get("BRIDGE_DYNAMIC_CONFIG_PATH") or os.path.expanduser(
            "~/.config/cli-agent-bridge/dynamic_config.json"
        )
        with self._lock:
            now = time.monotonic() if now_s is None else now_s
            if self._checked_at is not None and 0 <= now - self._checked_at < self._stat_ttl_s:
                return self._last_valid
            self._checked_at = now
            try:
                data = read_config_snapshot(path)
                if data is None:
                    self._check_missing(path)
                    data = {}
                else:
                    self._seen_paths.add(path)
                candidate = validate_policy_config(_overrides(cast(dict[str, object], data)))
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
