"""Резолвер флагов и параметров AGY поверх SSOT пути dynamic_config."""

from __future__ import annotations

import json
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

_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS: frozenset[str] = frozenset({"0", "false", "no", "off"})

ConfigPathSource = Literal["agy_dynamic_config", "legacy_dynamic_config", "none"]
FlagValueSource = Literal[
    "agy_dynamic_config",
    "legacy_dynamic_config",
    "env",
    "default",
    "corrupt_fallback",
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


def _nonempty_str(raw: str | None) -> str | None:
    """Вернуть строку без изменений, если она содержит непробельные символы."""
    return raw if raw is not None and raw.strip() else None


def _parse_bool_str(raw: str) -> bool | None:
    """Разобрать булеву строку из окружения или JSON-снимка."""
    normalized = raw.strip().lower()
    if normalized in _TRUTHY_STRINGS:
        return True
    if normalized in _FALSY_STRINGS:
        return False
    return None


def _parse_snapshot_bool(raw: object) -> bool | None:
    """Преобразовать значение булева флага из JSON-снимка."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return _parse_bool_str(raw)
    return None


def _coerce_snapshot_mapping(raw_obj: object) -> Mapping[str, object]:
    """Убедиться, что разобранный снимок — словарь со строковыми ключами."""
    if not isinstance(raw_obj, Mapping):
        raise TypeError("dynamic config snapshot must be a JSON object")
    raw_mapping = cast(Mapping[object, object], raw_obj)
    normalized: dict[str, object] = {}
    for raw_key, raw_val in raw_mapping.items():
        if not isinstance(raw_key, str):
            raise TypeError("dynamic config snapshot keys must be strings")
        normalized[raw_key] = raw_val
    return normalized


def _read_json_snapshot(path: Path) -> Mapping[str, object]:
    """Прочитать JSON-объект конфигурации с диска без глобального кэша."""
    raw_obj: object = json.loads(path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
    return _coerce_snapshot_mapping(raw_obj)


def _load_snapshot_mapping(
    selected_path: str,
    reader: SnapshotReader | None,
) -> tuple[Mapping[str, object] | None, str | None]:
    """Загрузить снимок выбранного файла, вернув диагностику при сбое."""
    active_reader = _read_json_snapshot if reader is None else reader
    try:
        raw_loaded: object = active_reader(Path(selected_path).expanduser())
        loaded = _coerce_snapshot_mapping(raw_loaded)
    except (OSError, ValueError, TypeError) as exc:
        return (None, f"{type(exc).__name__}: {exc}")
    return (loaded, None)


def _validate_tool_calls_cap(value: object, field_name: str) -> int:
    """Проверить, что лимит tool_calls является целым числом в диапазоне 1..512."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {type(value).__name__}")
    if value < MIN_AGY_TOOL_CALLS or value > MAX_AGY_TOOL_CALLS:
        msg = f"{field_name} must be in {MIN_AGY_TOOL_CALLS}..{MAX_AGY_TOOL_CALLS}, got {value}"
        raise ValueError(msg)
    return value


def _resolve_from_snapshot(
    key: str,
    raw_value: object,
    origin: AgyConfigOrigin,
) -> AgyFlagResolution:
    """Вычислить булев флаг из значения, найденного в JSON-снимке."""
    parsed_snapshot = _parse_snapshot_bool(raw_value)
    if parsed_snapshot is None:
        return AgyFlagResolution(
            value=False,
            source="corrupt_fallback",
            selected_path=origin.selected_path,
            diagnostic=f"invalid bool snapshot value for {key}: {raw_value!r}",
        )
    source: FlagValueSource = (
        origin.path_source if origin.path_source != "none" else "agy_dynamic_config"
    )
    return AgyFlagResolution(
        value=parsed_snapshot,
        source=source,
        selected_path=origin.selected_path,
    )


def _resolve_from_env(
    key: str,
    raw_env: str,
    default: bool,
    selected_path: str | None,
) -> AgyFlagResolution:
    """Вычислить булев флаг из непустого строкового значения окружения."""
    parsed_env = _parse_bool_str(raw_env)
    if parsed_env is not None:
        return AgyFlagResolution(
            value=parsed_env,
            source="env",
            selected_path=selected_path,
        )
    return AgyFlagResolution(
        value=bool(default),
        source="default",
        selected_path=selected_path,
        diagnostic=f"invalid bool env value for {key}: {raw_env!r}",
    )


def select_agy_config_path(
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, ConfigPathSource]:
    """Выбрать путь dynamic_config AGY и его источник поверх SSOT-резолвера."""
    environment = os.environ if env is None else env
    selected = resolve_agy_dynamic_config_env_str(environment)
    if selected is None:
        return (None, "none")
    if _nonempty_str(environment.get(AGY_DYNAMIC_CONFIG_ENV)) is not None:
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
    resolved_origin = AgyConfigOrigin() if origin is None else origin
    if snapshot is not None and key in snapshot:
        return _resolve_from_snapshot(key, snapshot[key], resolved_origin)

    environment = os.environ if env is None else env
    raw_env = _nonempty_str(environment.get(key))
    if raw_env is not None:
        return _resolve_from_env(key, raw_env, default, resolved_origin.selected_path)

    return AgyFlagResolution(
        value=bool(default),
        source="default",
        selected_path=resolved_origin.selected_path,
    )


def load_agy_bool_flag(
    key: str,
    *,
    default: bool = False,
    env: Mapping[str, str] | None = None,
    reader: SnapshotReader | None = None,
) -> AgyFlagResolution:
    """Прочитать выбранный файл конфигурации и вычислить булев флаг AGY."""
    environment = os.environ if env is None else env
    selected_path, path_source = select_agy_config_path(environment)
    if selected_path is None:
        return resolve_agy_bool_flag(
            key,
            default=default,
            env=environment,
            snapshot=None,
            origin=AgyConfigOrigin(),
        )

    snapshot, error = _load_snapshot_mapping(selected_path, reader)
    if error is not None:
        return AgyFlagResolution(
            value=False,
            source="corrupt_fallback",
            selected_path=selected_path,
            diagnostic=error,
        )

    return resolve_agy_bool_flag(
        key,
        default=default,
        env=environment,
        snapshot=snapshot,
        origin=AgyConfigOrigin(selected_path=selected_path, path_source=path_source),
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


def resolve_resilience_config_path(
    env: Mapping[str, str] | None = None,
    *,
    agy_scoped: bool = False,
) -> str:
    """Вернуть путь dynamic_config для контура устойчивости AGY или общего hub."""
    if agy_scoped:
        return select_agy_config_path(env)[0] or ""
    environment = os.environ if env is None else env
    return _nonempty_str(environment.get(HUB_DYNAMIC_CONFIG_ENV)) or ""


def read_agy_max_tool_calls_from_env(
    env: Mapping[str, str] | None = None,
    *,
    default: int = DEFAULT_AGY_MAX_TOOL_CALLS,
    reader: SnapshotReader | None = None,
) -> int:
    """Прочитать и провалидировать AGY_MAX_TOOL_CALLS из snapshot, env или default."""
    safe_default = _validate_tool_calls_cap(default, "default")
    environment = os.environ if env is None else env
    selected_path, _ = select_agy_config_path(environment)
    if selected_path is not None:
        snapshot, error = _load_snapshot_mapping(selected_path, reader)
        if error is not None:
            return safe_default
        if snapshot is not None and AGY_MAX_TOOL_CALLS_ENV in snapshot:
            return _validate_tool_calls_cap(
                snapshot[AGY_MAX_TOOL_CALLS_ENV],
                AGY_MAX_TOOL_CALLS_ENV,
            )

    raw_env = _nonempty_str(environment.get(AGY_MAX_TOOL_CALLS_ENV))
    if raw_env is None:
        return safe_default
    try:
        parsed = int(raw_env.strip())
    except ValueError as exc:
        msg = f"{AGY_MAX_TOOL_CALLS_ENV} must be an integer in {MIN_AGY_TOOL_CALLS}..{MAX_AGY_TOOL_CALLS}"
        raise ValueError(msg) from exc
    return _validate_tool_calls_cap(parsed, AGY_MAX_TOOL_CALLS_ENV)
