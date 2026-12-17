"""Резолвер флагов и параметров AGY поверх SSOT пути dynamic_config."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from core.agy_dynamic_config_path import (
    AGY_DYNAMIC_CONFIG_ENV,
    resolve_agy_dynamic_config_env_str,
)

HUB_DYNAMIC_CONFIG_ENV = "BRIDGE_DYNAMIC_CONFIG_PATH"
AGY_MAX_TOOL_CALLS_ENV = "AGY_MAX_TOOL_CALLS"
MIN_AGY_TOOL_CALLS = 1
DEFAULT_AGY_MAX_TOOL_CALLS = 64
MAX_AGY_TOOL_CALLS = 512

_TURN_FLAG_KEYS = (
    "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED",
    "BRIDGE_POST_CALL_CUTOFF_ENABLED",
    "BRIDGE_TOOL_JSON_REPAIR_ENABLED",
)
_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS: frozenset[str] = frozenset({"0", "false", "no", "off"})
_SNAPSHOT_ERRORS = (OSError, ValueError, TypeError, RuntimeError, RecursionError)

ConfigPathSource = Literal["agy_dynamic_config", "legacy_dynamic_config", "none"]
FlagValueSource = Literal[
    "agy_dynamic_config", "legacy_dynamic_config", "env", "default", "corrupt_fallback"
]
SnapshotReader = Callable[[Path], Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class AgyConfigOrigin:
    """Метаданные выбранного источника dynamic_config AGY."""

    selected_path: str | None = None
    path_source: ConfigPathSource = "none"


@dataclass(frozen=True, slots=True)
class AgyFlagResolution:
    """Неизменяемый результат вычисления булева флага AGY."""

    value: bool
    source: FlagValueSource
    selected_path: str | None = None
    diagnostic: str | None = None


@dataclass(frozen=True, slots=True)
class AgyTurnConfigSnapshot:
    """Единый неизменяемый снимок флагов и лимитов AGY на ход _ToolTurn."""

    max_calls: int
    cap_cutoff_enabled: bool
    post_call_cutoff_enabled: bool
    tool_json_repair_enabled: bool


def _nonempty_str(raw: str | None) -> str | None:
    return raw if raw is not None and raw.strip() else None


def _parse_bool(raw: object, *, allow_bool: bool = False) -> bool | None:
    if allow_bool and isinstance(raw, bool):
        return raw
    norm = raw.strip().lower() if isinstance(raw, str) else ""
    if norm in _TRUTHY_STRINGS:
        return True
    return False if norm in _FALSY_STRINGS else None


def _coerce_snapshot_mapping(raw_obj: object) -> Mapping[str, object]:
    if not isinstance(raw_obj, Mapping):
        raise TypeError("dynamic config snapshot must be a JSON object")
    items = list(cast(Mapping[object, object], raw_obj).items())
    if not all(isinstance(k, str) for k, _ in items):
        raise TypeError("dynamic config snapshot keys must be strings")
    return cast(Mapping[str, object], dict(items))


def _load_snapshot_mapping(
    selected_path: str, reader: SnapshotReader | None
) -> tuple[Mapping[str, object] | None, str | None]:
    try:
        expanded = Path(selected_path).expanduser()
        if reader is None:
            raw_loaded: object = json.loads(expanded.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
        else:
            raw_loaded = reader(expanded)
        loaded = _coerce_snapshot_mapping(raw_loaded)
    except _SNAPSHOT_ERRORS as exc:
        logging.getLogger(__name__).warning(
            "agy_flag_config corrupt/unreadable: path=%s err=%s",
            selected_path,
            type(exc).__name__,
        )
        return (None, f"{type(exc).__name__}: {exc}")
    return (loaded, None)


def _validate_tool_calls_cap(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer, got {type(value).__name__}")
    if not MIN_AGY_TOOL_CALLS <= value <= MAX_AGY_TOOL_CALLS:
        raise ValueError(f"{field} must be in 1..{MAX_AGY_TOOL_CALLS}, got {value}")
    return value


def _parse_positive_cap(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        value = int(raw.strip()) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return min(value, MAX_AGY_TOOL_CALLS) if value >= MIN_AGY_TOOL_CALLS else None


def _resolve_from_snapshot(
    key: str, raw_value: object, origin: AgyConfigOrigin
) -> AgyFlagResolution:
    parsed = _parse_bool(raw_value, allow_bool=True)
    if parsed is None:
        diag = f"invalid bool snapshot value for {key}: {raw_value!r}"
        return AgyFlagResolution(False, "corrupt_fallback", origin.selected_path, diag)
    src: FlagValueSource = (
        origin.path_source if origin.path_source != "none" else "agy_dynamic_config"
    )
    return AgyFlagResolution(parsed, src, origin.selected_path)


def _select_turn_config_path(
    default_path: Path | None, env: Mapping[str, str]
) -> str | None:
    if (explicit := _nonempty_str(env.get(AGY_DYNAMIC_CONFIG_ENV))) is not None:
        return explicit
    if default_path is None:
        return None
    try:
        expanded = default_path.expanduser()
        return str(expanded) if os.path.lexists(expanded) else None
    except (OSError, RuntimeError):
        return str(default_path)


def _resolve_turn_max_calls(
    snapshot: Mapping[str, object] | None, env: Mapping[str, str], safe_default: int
) -> int:
    if snapshot is not None and AGY_MAX_TOOL_CALLS_ENV in snapshot:
        parsed = _parse_positive_cap(snapshot[AGY_MAX_TOOL_CALLS_ENV])
        if parsed is not None:
            return parsed
    parsed_env = _parse_positive_cap(_nonempty_str(env.get(AGY_MAX_TOOL_CALLS_ENV)))
    return safe_default if parsed_env is None else parsed_env


def select_agy_config_path(
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, ConfigPathSource]:
    """Выбрать путь dynamic_config AGY и его источник поверх SSOT-резолвера."""
    env_map = os.environ if env is None else env
    selected = resolve_agy_dynamic_config_env_str(env_map)
    if selected is None:
        return (None, "none")
    if _nonempty_str(env_map.get(AGY_DYNAMIC_CONFIG_ENV)) is not None:
        return (selected, "agy_dynamic_config")
    return (selected, "legacy_dynamic_config")


def resolve_agy_bool_flag(
    key: str,
    *,
    default: bool = False,
    env: Mapping[str, str] | None = None,
    snapshot: Mapping[str, object] | None = None,
    origin: AgyConfigOrigin | None = None,
) -> AgyFlagResolution:
    """Чисто вычислить булев флаг по приоритету snapshot -> env -> default."""
    orig = AgyConfigOrigin() if origin is None else origin
    if snapshot is not None and key in snapshot:
        return _resolve_from_snapshot(key, snapshot[key], orig)
    env_map = os.environ if env is None else env
    if (raw_env := _nonempty_str(env_map.get(key))) is None:
        return AgyFlagResolution(bool(default), "default", orig.selected_path)
    if (parsed := _parse_bool(raw_env)) is not None:
        return AgyFlagResolution(parsed, "env", orig.selected_path)
    diag = f"invalid bool env value for {key}: {raw_env!r}"
    return AgyFlagResolution(bool(default), "default", orig.selected_path, diag)


def load_agy_bool_flag(
    key: str,
    *,
    default: bool = False,
    env: Mapping[str, str] | None = None,
    reader: SnapshotReader | None = None,
) -> AgyFlagResolution:
    """Прочитать выбранный файл конфигурации и вычислить булев флаг AGY."""
    env_map = os.environ if env is None else env
    selected_path, path_source = select_agy_config_path(env_map)
    if selected_path is None:
        return resolve_agy_bool_flag(key, default=default, env=env_map)
    snapshot, error = _load_snapshot_mapping(selected_path, reader)
    if error is not None:
        return AgyFlagResolution(False, "corrupt_fallback", selected_path, error)
    origin = AgyConfigOrigin(selected_path, path_source)
    return resolve_agy_bool_flag(
        key, default=default, env=env_map, snapshot=snapshot, origin=origin
    )


def read_agy_flag_bool(
    key: str,
    *,
    default: bool = False,
    env: Mapping[str, str] | None = None,
    reader: SnapshotReader | None = None,
) -> bool:
    """Вернуть итоговое булево значение флага AGY для тонких фасадов."""
    return load_agy_bool_flag(key, default=default, env=env, reader=reader).value


def load_agy_turn_flags(
    default_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    default_max_calls: int = DEFAULT_AGY_MAX_TOOL_CALLS,
    reader: SnapshotReader | None = None,
) -> AgyTurnConfigSnapshot:
    """Прочитать AGY snapshot один раз за ход _ToolTurn без fallback на hub."""
    safe_default = _validate_tool_calls_cap(default_max_calls, "default_max_calls")
    env_map = os.environ if env is None else env
    selected = _select_turn_config_path(default_path, env_map)
    snapshot: Mapping[str, object] | None = None
    origin = AgyConfigOrigin()
    if selected is not None:
        snapshot, error = _load_snapshot_mapping(selected, reader)
        if error is not None:
            return AgyTurnConfigSnapshot(safe_default, False, False, False)
        origin = AgyConfigOrigin(selected, "agy_dynamic_config")
    cap, post, repair = (
        resolve_agy_bool_flag(k, env=env_map, snapshot=snapshot, origin=origin).value
        for k in _TURN_FLAG_KEYS
    )
    max_calls = _resolve_turn_max_calls(snapshot, env_map, safe_default)
    return AgyTurnConfigSnapshot(max_calls, cap, post, repair)


def resolve_resilience_config_path(
    env: Mapping[str, str] | None = None, *, agy_scoped: bool = False
) -> str:
    """Вернуть путь dynamic_config для контура устойчивости AGY или общего hub."""
    if agy_scoped:
        return select_agy_config_path(env)[0] or ""
    env_map = os.environ if env is None else env
    return _nonempty_str(env_map.get(HUB_DYNAMIC_CONFIG_ENV)) or ""


def read_agy_max_tool_calls_from_env(
    env: Mapping[str, str] | None = None,
    *,
    default: int = DEFAULT_AGY_MAX_TOOL_CALLS,
    reader: SnapshotReader | None = None,
) -> int:
    """Прочитать и провалидировать AGY_MAX_TOOL_CALLS из snapshot, env или default."""
    safe_default = _validate_tool_calls_cap(default, "default")
    env_map = os.environ if env is None else env
    selected, _ = select_agy_config_path(env_map)
    if selected is not None:
        snapshot, error = _load_snapshot_mapping(selected, reader)
        if error is not None:
            return safe_default
        if snapshot is not None and AGY_MAX_TOOL_CALLS_ENV in snapshot:
            return _validate_tool_calls_cap(
                snapshot[AGY_MAX_TOOL_CALLS_ENV], AGY_MAX_TOOL_CALLS_ENV
            )
    raw_env = _nonempty_str(env_map.get(AGY_MAX_TOOL_CALLS_ENV))
    if raw_env is None:
        return safe_default
    try:
        parsed = int(raw_env.strip())
    except ValueError as exc:
        msg = f"{AGY_MAX_TOOL_CALLS_ENV} must be an integer in {MIN_AGY_TOOL_CALLS}..{MAX_AGY_TOOL_CALLS}"
        raise ValueError(msg) from exc
    return _validate_tool_calls_cap(parsed, AGY_MAX_TOOL_CALLS_ENV)
