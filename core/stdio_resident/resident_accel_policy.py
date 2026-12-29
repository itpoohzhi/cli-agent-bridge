"""Неизменяемая политика ускорителей резидентного пути AGY без fallback на hub."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import astuple, dataclass, replace
from pathlib import Path
from typing import Final, Literal, cast

from core.agy_dynamic_config_path import AGY_DYNAMIC_CONFIG_ENV, resolve_agy_dynamic_config_path
from core.agy_snapshot_limits import snapshot_read_limits, snapshot_size_error

CompactSchemaMode = Literal["off", "balanced"]
_Snapshot = Mapping[str, object] | None
_BoolResolver = Callable[[str, Mapping[str, str], _Snapshot], tuple[bool, str]]

RESIDENT_TIMING_FLAG: Final[str] = "BRIDGE_RESIDENT_TIMING_ENABLED"
RESIDENT_PRESSURE_ADMISSION_FLAG: Final[str] = "BRIDGE_RESIDENT_PRESSURE_ADMISSION_ENABLED"
RESIDENT_DEMAND_STANDBY_FLAG: Final[str] = "BRIDGE_RESIDENT_DEMAND_STANDBY_ENABLED"
EMULATE_ISOLATION_FLAG: Final[str] = "AGY_RESIDENT_EMULATE_ISOLATION_ENABLED"
PROTOCOL_FIRST_FLAG: Final[str] = "BRIDGE_RESIDENT_PROTOCOL_FIRST_ENABLED"
FRAME_ADMISSION_FLAG: Final[str] = "BRIDGE_RESIDENT_FRAME_ADMISSION_ENABLED"
COMPACT_TOOL_SCHEMA_MODE_FLAG: Final[str] = "BRIDGE_COMPACT_TOOL_SCHEMA_MODE"
COMPACT_DIGEST_CLEANUP_ENABLED_FLAG: Final[str] = "BRIDGE_COMPACT_DIGEST_CLEANUP_ENABLED"
ACCEL_BOOL_FLAGS: Final[tuple[str, ...]] = (
    RESIDENT_TIMING_FLAG, RESIDENT_PRESSURE_ADMISSION_FLAG, RESIDENT_DEMAND_STANDBY_FLAG,
    EMULATE_ISOLATION_FLAG, PROTOCOL_FIRST_FLAG, FRAME_ADMISSION_FLAG,
)
DEFAULT_COMPACT_MODE: Final[CompactSchemaMode] = "off"
_INT_SPECS: Final = (
    ("max_standby_slots_total", "BRIDGE_RESIDENT_MAX_STANDBY_SLOTS_TOTAL", 1, 0, 1, False),
    ("max_standby_rss_mb", "BRIDGE_RESIDENT_MAX_STANDBY_RSS_MB", 512, 64, 4096, True),
    ("min_free_mem_pct", "AGY_RESIDENT_MIN_FREE_MEM_PCT", 20, 5, 80, False),
)
_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSY: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_READ_ERRORS = (OSError, ValueError, TypeError, RuntimeError, RecursionError)
__all__ = (
    "ACCEL_BOOL_FLAGS", "COMPACT_DIGEST_CLEANUP_ENABLED_FLAG",
    "COMPACT_TOOL_SCHEMA_MODE_FLAG", "CompactSchemaMode",
    "DEFAULT_COMPACT_MODE", "EMULATE_ISOLATION_FLAG", "FRAME_ADMISSION_FLAG",
    "PROTOCOL_FIRST_FLAG", "RESIDENT_DEMAND_STANDBY_FLAG", "RESIDENT_PRESSURE_ADMISSION_FLAG",
    "RESIDENT_TIMING_FLAG", "ResidentAccelPolicy",
    "load_resident_accel_policy", "resolve_resident_accel_policy",
)


@dataclass(frozen=True, slots=True)
class ResidentAccelPolicy:
    """Эффективные флаги и жёсткие лимиты ускорителей на один ход."""

    timing_enabled: bool = False
    pressure_admission_enabled: bool = False
    demand_standby_enabled: bool = False
    emulate_isolation_enabled: bool = False
    protocol_first_enabled: bool = False
    frame_admission_enabled: bool = False
    compact_tool_schema_mode: CompactSchemaMode = DEFAULT_COMPACT_MODE
    max_standby_slots_total: int = 1
    max_standby_rss_mb: int = 512
    min_free_mem_pct: int = 20
    corrupt: bool = False

    def policy_digest(self) -> str:
        """SHA-256 дайджест канонического JSON-кортежа всех полей политики."""
        raw = json.dumps(astuple(self), separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(raw.encode("ascii")).hexdigest()

    def stable_policy_digest(self, *, ignore_compact_mode: bool = False) -> str:
        """Дайджест политики; при ignore_compact_mode режим схем нормализуется в "off"."""
        if not ignore_compact_mode:
            return self.policy_digest()
        return replace(self, compact_tool_schema_mode=DEFAULT_COMPACT_MODE).policy_digest()

    def is_any_enabled(self) -> bool:
        """True, если включён любой флаг ускорителя или компактный режим схем."""
        return any(astuple(self)[:6]) or self.compact_tool_schema_mode != DEFAULT_COMPACT_MODE


def _parse_bool(raw: object) -> tuple[bool, bool]:
    """Вернуть (значение, валидность) для сырого булева значения."""
    if isinstance(raw, bool):
        return (raw, True)
    norm = raw.strip().lower() if isinstance(raw, str) else ""
    if norm in _TRUTHY:
        return (True, True)
    return (False, norm in _FALSY)


def _resolve_bool(
    key: str, snapshot: _Snapshot, env: Mapping[str, str], resolver: _BoolResolver | None,
) -> tuple[bool, bool]:
    if resolver is not None:
        val, src = resolver(key, env, snapshot)
        return (False, False) if src == "corrupt_fallback" else (val is True, True)
    if snapshot is not None and key in snapshot:
        return _parse_bool(snapshot[key])
    raw_env = env.get(key)
    if raw_env is None or not raw_env.strip():
        return (False, True)
    return _parse_bool(raw_env)


def _resolve_compact_mode(
    snapshot: _Snapshot, env: Mapping[str, str], *, cleanup_enabled: bool = False,
) -> CompactSchemaMode:
    if cleanup_enabled:
        return DEFAULT_COMPACT_MODE
    raw: object = (
        snapshot[COMPACT_TOOL_SCHEMA_MODE_FLAG]
        if snapshot is not None and COMPACT_TOOL_SCHEMA_MODE_FLAG in snapshot
        else env.get(COMPACT_TOOL_SCHEMA_MODE_FLAG, "")
    )
    norm = raw.strip().lower() if isinstance(raw, str) else ""
    return "balanced" if norm == "balanced" else DEFAULT_COMPACT_MODE


def _parse_int(raw: object) -> int | None:
    if type(raw) is int:
        return raw
    if isinstance(raw, str) and (text := raw.strip()).isascii() and text.isdigit():
        return int(text)
    return None


def _resolve_int(
    snapshot: _Snapshot, env: Mapping[str, str], spec: tuple[str, str, int, int, int, bool],
) -> tuple[int, bool]:
    key, env_key, default, lo, hi, positive = spec
    if snapshot is not None and key in snapshot:
        raw: object = snapshot[key]
    elif (raw_env := env.get(env_key)) is not None and raw_env.strip():
        raw = raw_env
    else:
        return (default, True)
    value = _parse_int(raw)
    if value is None or (positive and value <= 0):
        return (default, False)
    return (min(hi, max(lo, value)), True)


def resolve_resident_accel_policy(
    snapshot: _Snapshot, env: Mapping[str, str], *,
    bool_resolver: _BoolResolver | None = None, corrupt: bool = False,
) -> ResidentAccelPolicy:
    if corrupt or (snapshot is not None and not isinstance(snapshot, Mapping)):
        return ResidentAccelPolicy(corrupt=True)
    bools = tuple(_resolve_bool(k, snapshot, env, bool_resolver) for k in ACCEL_BOOL_FLAGS)
    ints = tuple(_resolve_int(snapshot, env, spec) for spec in _INT_SPECS)
    if not all(ok for _, ok in (*bools, *ints)):
        return ResidentAccelPolicy(corrupt=True)
    b0, b1, b2, b3, b4, b5 = (v for v, _ in bools)
    slots, rss, mem = (v for v, _ in ints)
    cleanup, _ = _resolve_bool(COMPACT_DIGEST_CLEANUP_ENABLED_FLAG, snapshot, env, bool_resolver)
    mode = _resolve_compact_mode(snapshot, env, cleanup_enabled=cleanup)
    return ResidentAccelPolicy(b0, b1, b2, b3, b4, b5, mode, slots, rss, mem)


def _select_config(default_path: str | Path | None, env: Mapping[str, str], *, use_home: bool) -> Path | None:
    if env.get(AGY_DYNAMIC_CONFIG_ENV, "").strip():
        return resolve_agy_dynamic_config_path(Path("."), env)
    if default_path is not None:
        base = Path(default_path).expanduser()
        return base if base.suffix == ".json" else resolve_agy_dynamic_config_path(base, env)
    if not use_home:
        return None
    home = Path(env["HOME"]) if "HOME" in env else Path.home()
    return resolve_agy_dynamic_config_path(home / ".dsh" / "bridges" / "agy-bridge", env)


def _read_config_items(path: Path, max_bytes: int) -> Mapping[str, object] | None:
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        raw_obj: object = json.load(stream)  # pyright: ignore[reportAny]
    if not isinstance(raw_obj, dict):
        return None
    items = cast(dict[object, object], raw_obj)
    if not all(isinstance(k, str) for k in items):
        return None
    return cast(Mapping[str, object], items)


def load_resident_accel_policy(
    default_path: str | Path | None = None, *, env: Mapping[str, str] | None = None,
) -> ResidentAccelPolicy:
    env_map = os.environ if env is None else env
    path = _select_config(default_path, env_map, use_home=(env is None or "HOME" in env_map))
    if path is None or not os.path.lexists(path):
        return resolve_resident_accel_policy(None, env_map)
    _, max_bytes = snapshot_read_limits(env_map)
    if snapshot_size_error(str(path), max_bytes) is not None:
        return ResidentAccelPolicy(corrupt=True)
    try:
        items = _read_config_items(path, max_bytes)
        if items is None:
            return ResidentAccelPolicy(corrupt=True)
        return resolve_resident_accel_policy(items, env_map)
    except _READ_ERRORS:
        return ResidentAccelPolicy(corrupt=True)
