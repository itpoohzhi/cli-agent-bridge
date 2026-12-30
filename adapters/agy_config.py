"""Классификация AGY-идентификаторов и разрешение конфигурации адаптера `agy` (W06).

Мутируемые коллекции только instance-owned (`M-MOD-I4`): модульный уровень хранит лишь
неизменяемые `frozenset`/`tuple`. Секреты (`*KEY*`/`*TOKEN*`/`*SECRET*`) никогда не
попадают в снимок конфигурации и не мутируют `os.environ`.
"""

from __future__ import annotations

import json
import math
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Final, cast

from adapters.stdio_drivers.agy_config import AgyResidentConfig, load_agy_resident_config
from core.agy_dynamic_config_path import (
    AGY_DYNAMIC_CONFIG_ENV as AGY_DYNAMIC_CONFIG_ENV, resolve_agy_dynamic_config_path,
)
from core.backend_adapter import is_bridge_secret_name
from core.lossless_chunk_framing import is_chunk_framing_enabled
from core.lossless_contracts import LosslessLimits, resolve_lossless_limits
from core.lossless_delivery_capacity import resolve_limit_source

__all__ = [
    "AGY_DYNAMIC_CONFIG_ENV", "P12_DYNAMIC_FLAGS_ENV", "FLAG_LAZY_RELOAD",
    "AgyConfigCategory", "classify_agy_identifier", "AgyConfigSnapshot",
    "LosslessRuntimeConfig", "ReloadOutcome", "AgyConfigResolver",
]

P12_DYNAMIC_FLAGS_ENV: Final[str] = "BRIDGE_DYNAMIC_FLAGS_PATH"
FLAG_LAZY_RELOAD: Final[str] = "BRIDGE_AGY_LAZY_RELOAD_ENABLED"
_SECRET_MARKERS: Final[tuple[str, ...]] = ("KEY", "TOKEN", "SECRET", "AUTH_COOKIE")
_RELOADABLE_EXACT: Final[frozenset[str]] = frozenset(
    {"AGY_ZERO_CANON_ENABLED", "AGY_MAX_TOOL_CALLS", "AGY_BRIDGE_MAX_PROMPT_BYTES_CAP"}
)
_RELOADABLE_MARKERS: Final[tuple[str, ...]] = (
    "IMAGE_FALLBACK", "DYNAMIC", "CANARY", "CUTOFF", "LOSSLESS", "RECOVERY",
    "HYGIENE", "RESILIENCE", "MASK", "PAUSE", "FALLBACK",
)
_COMPAT_PREFIXES: Final[tuple[str, ...]] = ("AGY_LEGACY_", "AGY_COMPAT_", "AGY_OLD_")
_NON_ENV_EXACT: Final[frozenset[str]] = frozenset({"AGY_BRIDGE_PREFIX"})
_NON_ENV_PREFIXES: Final[tuple[str, ...]] = ("AGY_STREAM_", "AGY_EVENT_", "AGY_SCHEMA_", "AGY_PROTOCOL_")
_TRUE_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_IMAGE_FALLBACK_KEYS: Final[tuple[str, ...]] = (
    "image_fallback_enabled", "AGY_IMAGE_FALLBACK_ENABLED", "IMAGE_FALLBACK_ENABLED",
)

class AgyConfigCategory(str, Enum):
    """Категория жизненного цикла AGY-идентификатора."""

    STARTUP = "startup"
    RELOADABLE = "reloadable"
    SECRET = "secret"
    COMPAT_ALIAS = "compat_alias"
    NON_ENV = "non_env"

def classify_agy_identifier(name: str) -> AgyConfigCategory:
    """Детерминированно относит `AGY_*`-идентификатор к одной из 5 категорий."""
    upper = name.upper()
    if any(marker in upper for marker in _SECRET_MARKERS):
        return AgyConfigCategory.SECRET
    if upper in _RELOADABLE_EXACT or any(marker in upper for marker in _RELOADABLE_MARKERS):
        return AgyConfigCategory.RELOADABLE
    if upper.startswith(_COMPAT_PREFIXES):
        return AgyConfigCategory.COMPAT_ALIAS
    if upper in _NON_ENV_EXACT or upper.startswith(_NON_ENV_PREFIXES):
        return AgyConfigCategory.NON_ENV
    return AgyConfigCategory.STARTUP

@dataclass(frozen=True, slots=True)
class AgyConfigSnapshot:
    """Неизменяемый снимок конфигурации ревизии `revision` (OPEN-10 code defaults)."""

    revision: int
    dynamic_config_path: Path
    p12_flags_path: Path | None
    max_concurrent: int = 32
    request_queue_size: int = 64
    queue_timeout_s: float = 900.0
    timeout_s: float = 1800.0
    first_token_timeout_s: float = 720.0
    ext_idle_timeout_s: float = 1800.0
    ext_max_timeout_s: float = 3600.0
    req_budget_s: float = 3600.0
    keepalive_s: float = 15.0
    max_tool_calls: int = 0
    tool_call_cap_cutoff_enabled: bool = False
    image_fallback_enabled: bool = False
    zero_canon_enabled: bool = False
    resident: AgyResidentConfig = field(default_factory=AgyResidentConfig)
    lossless: LosslessLimits = field(default_factory=LosslessLimits)
    chunk_framing_enabled: bool = True

@dataclass(frozen=True, slots=True)
class ReloadOutcome:
    """Результат одной попытки `AgyConfigResolver.reload()`."""

    ok: bool
    revision: int
    kept_previous: bool = False
    error: str = ""

def _scrub_secrets(raw_env: Mapping[str, str]) -> dict[str, str]:
    """Отбрасывает из снимка env любые ключи-секреты моста (THREAT-002)."""
    return {
        name: value for name, value in raw_env.items()
        if not is_bridge_secret_name(name) and classify_agy_identifier(name) != AgyConfigCategory.SECRET
    }

def _resolve_p12_path(env: Mapping[str, str]) -> Path | None:
    """Разрешает `BRIDGE_DYNAMIC_FLAGS_PATH` отдельно от AGY dynamic-конфига."""
    raw = env.get(P12_DYNAMIC_FLAGS_ENV)
    return Path(raw.strip()).expanduser() if raw is not None and raw.strip() else None

def _read_json_file(path: Path) -> dict[str, object]:
    """Читает JSON-объект; бросает `ValueError` при ошибке чтения/парсинга/не-объекте."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    try:
        parsed = cast("object", json.loads(raw))
    except ValueError as exc:
        raise ValueError(f"invalid json in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object in {path}, got {type(parsed).__name__}")
    return cast("dict[str, object]", parsed)

def _as_int(data: Mapping[str, object], key: str, default: int) -> int:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{key} must be int, got {val!r}")
    return val

def _as_float(data: Mapping[str, object], key: str, default: float) -> float:
    val = data.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{key} must be number, got {val!r}")
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{key} must be finite > 0, got {fval!r}")
    return fval

def _as_bool(data: Mapping[str, object], key: str, default: bool) -> bool:
    val = data.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be bool, got {val!r}")
    return val

def _resolve_int(
    data: Mapping[str, object] | None, env: Mapping[str, str], key: str, env_key: str, default: int
) -> int:
    """Приоритет: валидное поле файла > валидная переменная окружения > `default`."""
    if data is not None and (key in data or env_key in data):
        return _as_int(data, key if key in data else env_key, default)
    raw = env.get(env_key)
    if raw is not None and raw.strip():
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{env_key} must be int, got {raw!r}") from exc
    return default

def _resolve_float(
    data: Mapping[str, object] | None, env: Mapping[str, str], key: str, env_key: str, default: float
) -> float:
    """Приоритет: валидное поле файла > валидная переменная окружения > `default`."""
    if data is not None and (key in data or env_key in data):
        return _as_float(data, key if key in data else env_key, default)
    raw = env.get(env_key)
    if raw is None or not raw.strip():
        return default
    try:
        fval = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{env_key} must be float, got {raw!r}") from exc
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{env_key} must be finite > 0, got {fval!r}")
    return fval

def _resolve_bool(
    data: Mapping[str, object] | None, env: Mapping[str, str], key: str, env_key: str, default: bool
) -> bool:
    """Приоритет: валидное поле файла > валидная переменная окружения > `default`."""
    if data is not None and (key in data or env_key in data):
        return _as_bool(data, key if key in data else env_key, default)
    raw = env.get(env_key)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in _TRUE_VALUES:
        return True
    if norm in _FALSE_VALUES:
        return False
    raise ValueError(f"{env_key} must be bool, got {raw!r}")

def _resolve_bool_keys(
    data: Mapping[str, object] | None, env: Mapping[str, str], keys: tuple[str, ...], env_key: str, default: bool
) -> bool:
    """Приоритет: первый присутствующий в файле ключ из `keys` > переменная окружения > `default`."""
    if data is not None:
        for key in keys:
            if key in data:
                return _as_bool(data, key, default)
    return _resolve_bool(None, env, keys[0], env_key, default)

def _resolve_counts_flags(
    agy_data: Mapping[str, object] | None,
    p12_data: Mapping[str, object] | None,
    env: Mapping[str, str],
    base: AgyConfigSnapshot,
) -> dict[str, object]:
    """Разрешает целочисленные/булевы AGY- и P12-поля (клампы: 1..128, 16..4096)."""
    concurrent = _resolve_int(agy_data, env, "max_concurrent", "AGY_MAX_CONCURRENT", base.max_concurrent)
    q_size = _resolve_int(agy_data, env, "request_queue_size", "AGY_REQUEST_QUEUE_SIZE", base.request_queue_size)
    tool_calls = _resolve_int(agy_data, env, "max_tool_calls", "AGY_MAX_TOOL_CALLS", base.max_tool_calls)
    return {
        "max_concurrent": min(128, max(1, concurrent)),
        "request_queue_size": min(4096, max(16, q_size)),
        "max_tool_calls": max(0, tool_calls),
        "image_fallback_enabled": _resolve_bool_keys(
            agy_data, env, _IMAGE_FALLBACK_KEYS, "AGY_IMAGE_FALLBACK_ENABLED", base.image_fallback_enabled
        ),
        "zero_canon_enabled": _resolve_bool(
            agy_data, env, "zero_canon_enabled", "AGY_ZERO_CANON_ENABLED", base.zero_canon_enabled
        ),
        "tool_call_cap_cutoff_enabled": _resolve_bool(
            p12_data, {}, "tool_call_cap_cutoff_enabled",
            "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED", base.tool_call_cap_cutoff_enabled,
        ),
    }

_TIMEOUT_FIELD_ENV: Final[tuple[tuple[str, str], ...]] = (
    ("queue_timeout_s", "AGY_QUEUE_TIMEOUT_S"), ("timeout_s", "AGY_TIMEOUT_S"),
    ("first_token_timeout_s", "AGY_FIRST_TOKEN_TIMEOUT_S"), ("ext_idle_timeout_s", "AGY_EXT_IDLE_TIMEOUT_S"),
    ("ext_max_timeout_s", "AGY_EXT_MAX_TIMEOUT_S"), ("req_budget_s", "AGY_REQ_BUDGET_S"),
    ("keepalive_s", "AGY_KEEPALIVE_S"),
)

def _resolve_timeouts(
    agy_data: Mapping[str, object] | None, env: Mapping[str, str], base: AgyConfigSnapshot
) -> dict[str, object]:
    """Разрешает все float-таймауты AGY-домена: файл > startup env > default."""
    result: dict[str, object] = {}
    for field_name, env_name in _TIMEOUT_FIELD_ENV:
        default_val = cast(float, getattr(base, field_name))
        result[field_name] = _resolve_float(agy_data, env, field_name, env_name, default_val)
    return result

@dataclass(frozen=True, slots=True)
class LosslessRuntimeConfig:
    """Типизированный результат резолва lossless-домена одного снимка."""

    lossless: LosslessLimits
    chunk_framing_enabled: bool


def _resolve_chunk_framing(
    agy_data: Mapping[str, object] | None, env: Mapping[str, str]
) -> bool:
    """AGY dynamic config JSON > startup env > default True (RATCHET-CONFIGSPLIT-001)."""
    if agy_data is not None and "chunk_framing_enabled" in agy_data:
        return _as_bool(agy_data, "chunk_framing_enabled", True)
    return is_chunk_framing_enabled(env)


def _resolve_lossless(
    agy_data: Mapping[str, object] | None, env: Mapping[str, str]
) -> LosslessRuntimeConfig:
    """Резолвит lossless-лимиты и framed-флаг: AGY dynamic config > startup env > default."""
    return LosslessRuntimeConfig(
        lossless=resolve_lossless_limits(env, agy_data),
        chunk_framing_enabled=_resolve_chunk_framing(agy_data, env),
    )


_StatSig = tuple[int, int] | None


def _file_sig(path: Path | None) -> _StatSig:
    """Возвращает `(st_mtime_ns, st_size)` файла или `None` при отсутствии/`OSError`."""
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _shadowed_keys_for(
    env: Mapping[str, str], agy_data: Mapping[str, object] | None
) -> tuple[str, ...]:
    """Возвращает ключи файла, затенённые startup env (SSOT capacity)."""
    _, shadowed = resolve_limit_source(env, agy_data)
    return ("lossless_max_chunks",) if shadowed else ()


class AgyConfigResolver:
    """Потокобезопасный держатель ревизируемого `AgyConfigSnapshot` адаптера `agy`."""
    _startup_env: dict[str, str]
    _dynamic_config_path: Path
    _p12_flags_path: Path | None
    _lock: threading.Lock
    _stat_lock: threading.Lock
    _snapshot: AgyConfigSnapshot
    _defaults: AgyConfigSnapshot
    _lazy_reload_enabled: bool
    _last_stat_sig: tuple[tuple[int, int] | None, tuple[int, int] | None]
    _shadowed_keys: tuple[str, ...]
    _last_agy_data: dict[str, object] | None

    def __init__(self, release_root: Path, env: Mapping[str, str] | None = None) -> None:
        """Строит снимок ревизии 1 из startup env + валидных AGY/P12 файлов, иначе defaults."""
        source_env = dict(os.environ if env is None else env)
        self._startup_env = _scrub_secrets(source_env)
        self._dynamic_config_path = resolve_agy_dynamic_config_path(release_root, self._startup_env)
        self._p12_flags_path = _resolve_p12_path(self._startup_env)
        self._lock = threading.Lock()
        self._stat_lock = threading.Lock()
        self._lazy_reload_enabled = (
            self._startup_env.get(FLAG_LAZY_RELOAD, "").strip().lower() in _TRUE_VALUES
        )
        self._last_stat_sig = self._current_stat_sig()
        self._shadowed_keys = ()
        self._last_agy_data = None
        resident_cfg = load_agy_resident_config(self._startup_env)
        self._defaults = defaults = AgyConfigSnapshot(
            revision=1, dynamic_config_path=self._dynamic_config_path,
            p12_flags_path=self._p12_flags_path, resident=resident_cfg,
        )
        self._snapshot = self._init_snapshot(defaults, resident_cfg)

    def _init_snapshot(
        self, defaults: AgyConfigSnapshot, resident_cfg: AgyResidentConfig
    ) -> AgyConfigSnapshot:
        """Читает начальные AGY/P12 файлы с откатом на env-only и затем defaults."""
        try:
            agy_data, p12_data = self._read_domain_files()
            snap = self._compose_snapshot(1, agy_data, p12_data, base=defaults, resident=resident_cfg)
            self._last_agy_data = agy_data
            self._shadowed_keys = _shadowed_keys_for(self._startup_env, agy_data)
            return snap
        except ValueError:
            try:
                # Битый AGY/P12 JSON: env-only резолв без файлов, чтобы не терять
                # startup-override владельца (прежний путь `defaults` опускал их).
                return self._compose_snapshot(1, None, None, base=defaults, resident=resident_cfg)
            except ValueError:
                return defaults

    def _current_stat_sig(self) -> tuple[_StatSig, _StatSig]:
        """Дешёвая stat-сигнатура AGY и P12 конфигов без открытия файлов."""
        return (_file_sig(self._dynamic_config_path), _file_sig(self._p12_flags_path))

    def _compose_snapshot(
        self, revision: int, agy_data: Mapping[str, object] | None,
        p12_data: Mapping[str, object] | None, *, base: AgyConfigSnapshot,
        resident: AgyResidentConfig,
    ) -> AgyConfigSnapshot:
        """Собирает снимок ревизии: валидный файл > startup env > default."""
        fields = _resolve_counts_flags(agy_data, p12_data, self._startup_env, base)
        timeouts = _resolve_timeouts(agy_data, self._startup_env, base)
        lossless_cfg = _resolve_lossless(agy_data, self._startup_env)
        return AgyConfigSnapshot(
            revision=revision, dynamic_config_path=self._dynamic_config_path,
            p12_flags_path=self._p12_flags_path, resident=resident,
            lossless=lossless_cfg.lossless,
            chunk_framing_enabled=lossless_cfg.chunk_framing_enabled,
            **fields, **timeouts,
        )

    def _read_domain_files(self) -> tuple[dict[str, object] | None, dict[str, object] | None]:
        """Читает AGY- и P12-файлы раздельно; поднимает `ValueError` при битом JSON."""
        agy_data = _read_json_file(self._dynamic_config_path) if self._dynamic_config_path.exists() else None
        p12_path = self._p12_flags_path
        p12_data = _read_json_file(p12_path) if p12_path is not None and p12_path.exists() else None
        return agy_data, p12_data

    def snapshot(self) -> AgyConfigSnapshot:
        """O(1) потокобезопасное чтение текущего неизменяемого снимка."""
        if self._lazy_reload_enabled and self._current_stat_sig() != self._last_stat_sig:
            with self._stat_lock:
                sig = self._current_stat_sig()
                if sig != self._last_stat_sig:
                    self.reload()
                    self._last_stat_sig = sig
        return self._snapshot

    def reload(self) -> ReloadOutcome:
        """Перечитывает AGY/P12 файлы раздельно; при ошибке сохраняет прошлую revision."""
        with self._lock:
            current = self._snapshot
            sig = self._current_stat_sig()
            try:
                agy_data, p12_data = self._read_domain_files()
                next_snap = self._compose_snapshot(
                    current.revision + 1, agy_data, p12_data,
                    base=self._defaults, resident=current.resident,
                )
            except ValueError as exc:
                self._last_stat_sig = sig
                return ReloadOutcome(ok=False, revision=current.revision, kept_previous=True, error=str(exc))
            self._snapshot = next_snap
            self._last_agy_data = agy_data
            self._shadowed_keys = _shadowed_keys_for(self._startup_env, agy_data)
            self._last_stat_sig = sig
            return ReloadOutcome(ok=True, revision=next_snap.revision)

    def limit_source_report(self) -> dict[str, object]:
        """Возвращает источник `max_chunks` и признак затенения файла startup env."""
        _ = self.snapshot()
        with self._lock:
            snap = self._snapshot
            agy_data = self._last_agy_data
        src, shadowed = resolve_limit_source(self._startup_env, agy_data)
        return {
            "max_chunks": snap.lossless.max_chunks,
            "revision": snap.revision,
            "source": src,
            "shadowed": shadowed,
        }

    def scrubbed_child_env(self, base_env: Mapping[str, str]) -> dict[str, str]:
        """Возвращает копию `base_env` строго без ключей моста (THREAT-002)."""
        return {
            name: value for name, value in base_env.items()
            if name not in ("BRIDGE_KEY", "AGY_BRIDGE_KEY") and not is_bridge_secret_name(name)
        }
