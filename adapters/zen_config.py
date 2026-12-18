"""Разрешение конфигурации и санитизация child env адаптера `opencode-zen` (Фаза 4).

Приоритет: ``dynamic_config.json`` (``O_NOFOLLOW``, fail-closed при битом/symlink JSON)
> ``startup env`` > defaults. Нет глобального изменяемого состояния (`M-MOD-I4`).
"""
from __future__ import annotations

import json
import math
import os
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from core.backend_adapter import is_bridge_secret_name

__all__ = ["ZenTransport", "ZenStandaloneProxy", "ZenConfigSnapshot", "ZenConfigResolver"]

ZenTransport = Literal["auto", "serve", "run"]
ZenStandaloneProxy = Literal["pool", "none"]

_EXACT_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {"OPENCODE_ZEN_BRIDGE_KEY", "BRIDGE_KEY", "AGY_BRIDGE_KEY", "DROID_DSH_BRIDGE_KEY"}
)
_SECRET_SUFFIXES: Final[tuple[str, ...]] = ("_API_KEY", "_TOKEN", "_SECRET", "_BRIDGE_KEY")
_TRUE_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_STANDALONE_PROXY_ENV: Final[str] = "OPENCODE_ZEN_BRIDGE_STANDALONE_PROXY"

_BOOL_FIELDS: Final[tuple[tuple[str, tuple[str, ...], tuple[str, ...], bool], ...]] = (
    ("realtime_serve_enabled", ("realtime_serve_enabled", "REALTIME_SERVE_ENABLED", "OPENCODE_ZEN_BRIDGE_REALTIME_SERVE_ENABLED"), ("OPENCODE_ZEN_BRIDGE_REALTIME_SERVE_ENABLED", "REALTIME_SERVE_ENABLED"), True),
    ("realtime_reasoning_enabled", ("realtime_reasoning_enabled", "OPENCODE_ZEN_REALTIME_REASONING_ENABLED", "OPENCODE_ZEN_BRIDGE_REALTIME_REASONING_ENABLED"), ("OPENCODE_ZEN_REALTIME_REASONING_ENABLED", "OPENCODE_ZEN_BRIDGE_REALTIME_REASONING_ENABLED"), True),
    ("zero_canon_enabled", ("zero_canon_enabled", "OPENCODE_ZERO_CANON_ENABLED", "OPENCODE_ZEN_BRIDGE_ZERO_CANON_ENABLED"), ("OPENCODE_ZERO_CANON_ENABLED", "OPENCODE_ZEN_BRIDGE_ZERO_CANON_ENABLED"), True),
    ("pgid_quarantine_enabled", ("pgid_quarantine_enabled", "OPENCODE_ZEN_BRIDGE_PGID_QUARANTINE_ENABLED"), ("OPENCODE_ZEN_BRIDGE_PGID_QUARANTINE_ENABLED",), True),
    ("log_rotation_enabled", ("log_rotation_enabled", "OPENCODE_ZEN_BRIDGE_LOG_ROTATION_ENABLED"), ("OPENCODE_ZEN_BRIDGE_LOG_ROTATION_ENABLED",), True),
)
_FLOAT_FIELDS: Final[tuple[tuple[str, tuple[str, ...], tuple[str, ...], float], ...]] = (
    ("timeout_s", ("timeout_s", "OPENCODE_ZEN_BRIDGE_TIMEOUT_S"), ("OPENCODE_ZEN_BRIDGE_TIMEOUT_S",), 1800.0),
    ("targeted_ttft_s", ("targeted_ttft_s", "BRIDGE_ZEN_TTFT_TIMEOUT_S"), ("BRIDGE_ZEN_TTFT_TIMEOUT_S",), 25.0),
    ("targeted_idle_s", ("targeted_idle_s", "BRIDGE_ZEN_IDLE_TIMEOUT_S"), ("BRIDGE_ZEN_IDLE_TIMEOUT_S",), 15.0),
    ("targeted_total_s", ("targeted_total_s", "BRIDGE_ZEN_TOTAL_TIMEOUT_S"), ("BRIDGE_ZEN_TOTAL_TIMEOUT_S",), 180.0),
    ("proxy_quota_cooldown_s", ("proxy_quota_cooldown_s", "OPENCODE_ZEN_PROXY_QUOTA_COOLDOWN_S"), ("OPENCODE_ZEN_PROXY_QUOTA_COOLDOWN_S",), 300.0),
    ("terminate_grace_s", ("terminate_grace_s",), ("OPENCODE_ZEN_TERMINATE_GRACE_S",), 1.0),
    ("cb_reset_s", ("cb_reset_s", "OPENCODE_ZEN_BRIDGE_CB_RESET_S"), ("OPENCODE_ZEN_BRIDGE_CB_RESET_S",), 1.0),
)

@dataclass(frozen=True, slots=True)
class ZenConfigSnapshot:
    """Неизменяемый снимок конфигурации адаптера `opencode-zen` ревизии `revision`."""
    revision: int
    transport: ZenTransport = "auto"
    standalone_proxy: ZenStandaloneProxy = "pool"
    realtime_serve_enabled: bool = True
    realtime_reasoning_enabled: bool = True
    zero_canon_enabled: bool = True
    pgid_quarantine_enabled: bool = True
    log_rotation_enabled: bool = True
    max_concurrent: int = 128
    timeout_s: float = 1800.0
    targeted_ttft_s: float = 25.0
    targeted_idle_s: float = 15.0
    targeted_total_s: float = 180.0
    proxy_quota_cooldown_s: float = 300.0
    cb_fail_threshold: int = 1_000_000
    terminate_grace_s: float = 1.0
    cb_reset_s: float = 1.0
    dynamic_config_path: Path | None = None
    catalog_path: Path | None = None

def _is_secret_key(name: str) -> bool:
    u = name.upper()
    return u in _EXACT_SECRET_KEYS or is_bridge_secret_name(name) or any(u.endswith(s) for s in _SECRET_SUFFIXES)

def _scrub_mapping(raw_env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in raw_env.items() if not _is_secret_key(k)}

def _read_regular_bytes_nofollow(path: Path) -> tuple[Literal["ok", "missing", "error"], bytes | None]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(os.fspath(path), flags)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "error", None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return "ok", handle.read()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "error", None
    finally:
        if fd >= 0:
            os.close(fd)

def _parse_json_object(raw: bytes) -> dict[str, object]:
    try:
        parsed = cast("object", json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid dynamic_config json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object, got {type(parsed).__name__}")
    return cast("dict[str, object]", parsed)

def _first_env(env: Mapping[str, str], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if (val := env.get(key)) is not None and val.strip():
            return val.strip()
    return None

def _json_pick(data: Mapping[str, object] | None, jkeys: tuple[str, ...]) -> tuple[bool, str, object]:
    if data is not None:
        for key in jkeys:
            if key in data:
                return True, key, data[key]
    return False, "", None

def _resolve_bool(data: Mapping[str, object] | None, env: Mapping[str, str], jkeys: tuple[str, ...], ekeys: tuple[str, ...], default: bool) -> bool:
    found, key, val = _json_pick(data, jkeys)
    if found:
        if not isinstance(val, bool):
            raise ValueError(f"{key} must be bool, got {val!r}")
        return val
    raw = _first_env(env, ekeys)
    if raw is None:
        return default
    if (norm := raw.lower()) in _TRUE_VALUES:
        return True
    if norm in _FALSE_VALUES:
        return False
    raise ValueError(f"{ekeys[0]} must be bool, got {raw!r}")

def _resolve_int(data: Mapping[str, object] | None, env: Mapping[str, str], jkeys: tuple[str, ...], ekeys: tuple[str, ...], default: int) -> int:
    found, key, val = _json_pick(data, jkeys)
    if found:
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"{key} must be int, got {val!r}")
        return val
    raw = _first_env(env, ekeys)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{ekeys[0]} must be int, got {raw!r}") from exc

def _resolve_float(data: Mapping[str, object] | None, env: Mapping[str, str], jkeys: tuple[str, ...], ekeys: tuple[str, ...], default: float) -> float:
    found, key, val = _json_pick(data, jkeys)
    if found:
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
            raise ValueError(f"{key} must be finite > 0, got {val!r}")
        return float(val)
    raw = _first_env(env, ekeys)
    if raw is None:
        return default
    try:
        fval = float(raw)
    except ValueError as exc:
        raise ValueError(f"{ekeys[0]} must be float, got {raw!r}") from exc
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{ekeys[0]} must be finite > 0, got {fval!r}")
    return fval

def _resolve_choice(data: Mapping[str, object] | None, env: Mapping[str, str], jkeys: tuple[str, ...], ekeys: tuple[str, ...], allowed: frozenset[str], default: str) -> str:
    found, key, val = _json_pick(data, jkeys)
    if found:
        if not isinstance(val, str) or val.strip().lower() not in allowed:
            raise ValueError(f"{key} must be in {sorted(allowed)}, got {val!r}")
        return val.strip().lower()
    raw = _first_env(env, ekeys)
    if raw is None:
        return default
    if (norm := raw.lower()) not in allowed:
        raise ValueError(f"{ekeys[0]} must be in {sorted(allowed)}, got {raw!r}")
    return norm

def _build_snapshot(revision: int, data: Mapping[str, object] | None, env: Mapping[str, str], dynamic_config_path: Path | None, catalog_path: Path | None) -> ZenConfigSnapshot:
    transport = cast(ZenTransport, _resolve_choice(data, env, ("transport", "OPENCODE_ZEN_BRIDGE_TRANSPORT"), ("OPENCODE_ZEN_BRIDGE_TRANSPORT",), frozenset({"auto", "serve", "run"}), "auto"))
    proxy = cast(ZenStandaloneProxy, _resolve_choice(data, env, ("standalone_proxy", _STANDALONE_PROXY_ENV), (_STANDALONE_PROXY_ENV,), frozenset({"pool", "none"}), "pool"))
    b = {n: _resolve_bool(data, env, jk, ek, d) for n, jk, ek, d in _BOOL_FIELDS}
    f = {n: _resolve_float(data, env, jk, ek, d) for n, jk, ek, d in _FLOAT_FIELDS}
    mc = _resolve_int(data, env, ("max_concurrent", "OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT"), ("OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT",), 128)
    cb = _resolve_int(data, env, ("cb_fail_threshold", "OPENCODE_ZEN_BRIDGE_CB_FAIL_THRESHOLD"), ("OPENCODE_ZEN_BRIDGE_CB_FAIL_THRESHOLD",), 1_000_000)
    return ZenConfigSnapshot(
        revision=revision, transport=transport, standalone_proxy=proxy,
        realtime_serve_enabled=b["realtime_serve_enabled"], realtime_reasoning_enabled=b["realtime_reasoning_enabled"],
        zero_canon_enabled=b["zero_canon_enabled"], pgid_quarantine_enabled=b["pgid_quarantine_enabled"],
        log_rotation_enabled=b["log_rotation_enabled"], max_concurrent=min(512, max(1, mc)),
        timeout_s=f["timeout_s"], targeted_ttft_s=f["targeted_ttft_s"], targeted_idle_s=f["targeted_idle_s"],
        targeted_total_s=f["targeted_total_s"], proxy_quota_cooldown_s=f["proxy_quota_cooldown_s"],
        cb_fail_threshold=max(1, cb), cb_reset_s=f["cb_reset_s"], terminate_grace_s=f["terminate_grace_s"],
        dynamic_config_path=dynamic_config_path, catalog_path=catalog_path,
    )

class ZenConfigResolver:
    """Потокобезопасный резолвер конфигурации адаптера `opencode-zen`."""
    def __init__(
        self, release_root: Path, env: Mapping[str, str] | None = None,
        dynamic_config_path: Path | None = None, catalog_path: Path | None = None,
    ) -> None:
        self._release_root: Path = release_root
        self._startup_env: dict[str, str] = _scrub_mapping(dict(os.environ if env is None else env))
        self._dynamic_config_path: Path | None = self._resolve_path(
            dynamic_config_path, ("OPENCODE_ZEN_BRIDGE_DYNAMIC_CONFIG_PATH", "ZEN_DYNAMIC_CONFIG_PATH"), release_root / "dynamic_config.json"
        )
        self._catalog_path: Path | None = self._resolve_path(
            catalog_path, ("OPENCODE_ZEN_CATALOG_PATH", "OPENCODE_ZEN_BRIDGE_CATALOG_STATE", "ZEN_CATALOG_PATH"), release_root / "state" / "zen-catalog.json"
        )
        self._lock: threading.RLock = threading.RLock()
        self._last_raw_bytes: bytes | None = None
        self._snapshot: ZenConfigSnapshot = self._init_snapshot()
    def _resolve_path(self, explicit: Path | None, env_keys: tuple[str, ...], default: Path) -> Path:
        if explicit is not None:
            return explicit
        val = _first_env(self._startup_env, env_keys)
        return Path(val).expanduser() if val is not None else default
    def _fallback_snapshot(self, revision: int) -> ZenConfigSnapshot:
        try:
            return _build_snapshot(revision, None, self._startup_env, self._dynamic_config_path, self._catalog_path)
        except ValueError:
            return ZenConfigSnapshot(revision, dynamic_config_path=self._dynamic_config_path, catalog_path=self._catalog_path)
    def _try_parse(self, raw: bytes, revision: int) -> ZenConfigSnapshot | None:
        try:
            return _build_snapshot(revision, _parse_json_object(raw), self._startup_env, self._dynamic_config_path, self._catalog_path)
        except ValueError:
            return None
    def _init_snapshot(self) -> ZenConfigSnapshot:
        if self._dynamic_config_path is not None:
            status, raw = _read_regular_bytes_nofollow(self._dynamic_config_path)
            if status == "ok" and raw is not None and (snap := self._try_parse(raw, 1)) is not None:
                self._last_raw_bytes = raw
                return snap
        return self._fallback_snapshot(1)
    def snapshot(self) -> ZenConfigSnapshot:
        """Возвращает снимок; инкрементирует `revision` при изменении файла/параметров."""
        with self._lock:
            if self._dynamic_config_path is None:
                return self._snapshot
            status, raw = _read_regular_bytes_nofollow(self._dynamic_config_path)
            if status == "missing" and self._last_raw_bytes is not None:
                self._last_raw_bytes = None
                self._snapshot = self._fallback_snapshot(self._snapshot.revision + 1)
            elif status == "ok" and raw is not None and raw != self._last_raw_bytes:
                if (updated := self._try_parse(raw, self._snapshot.revision + 1)) is not None:
                    self._last_raw_bytes, self._snapshot = raw, updated
            return self._snapshot
    def scrubbed_child_env(self, extra: Mapping[str, str] | None = None, *, snap: ZenConfigSnapshot | None = None) -> dict[str, str]:
        """Безопасное окружение для `opencode` без секретов и с учётом `standalone_proxy`."""
        merged = dict(self._startup_env)
        if extra:
            merged.update(extra)
        cleaned = _scrub_mapping(merged)
        if (snap if snap is not None else self.snapshot()).standalone_proxy == "none":
            _ = cleaned.pop(_STANDALONE_PROXY_ENV, None)
        return cleaned
