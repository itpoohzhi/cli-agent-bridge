import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from core.agy_dynamic_config_path import (
    AGY_DYNAMIC_CONFIG_ENV,
    resolve_agy_dynamic_config_path,
)

HUB_DYNAMIC_CONFIG_ENV = "BRIDGE_DYNAMIC_CONFIG_PATH"
AGY_MAX_TOOL_CALLS_ENV = "AGY_MAX_TOOL_CALLS"
MIN_AGY_TOOL_CALLS = 1
DEFAULT_AGY_MAX_TOOL_CALLS = 64
MAX_AGY_TOOL_CALLS = 512
SNAPSHOT_TTL_ENV: Final[str] = "AGY_FLAG_CACHE_TTL_S"
SNAPSHOT_MAX_BYTES_ENV: Final[str] = "AGY_DYNAMIC_CONFIG_MAX_BYTES"
DEFAULT_SNAPSHOT_TTL_S: Final[float] = 1.0
DEFAULT_SNAPSHOT_MAX_BYTES: Final[int] = 65536

_TURN_FLAG_KEYS = (
    "BRIDGE_TOOL_CALL_CAP_CUTOFF_ENABLED",
    "BRIDGE_POST_CALL_CUTOFF_ENABLED",
    "BRIDGE_TOOL_JSON_REPAIR_ENABLED",
)
_TRUTHY_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_STRINGS: frozenset[str] = frozenset({"0", "false", "no", "off"})
_SNAPSHOT_ERRORS = (OSError, ValueError, TypeError, RuntimeError, RecursionError)


def snapshot_read_limits(env: Mapping[str, str] | None = None) -> tuple[float, int]:
    """Вернуть (ttl_s, max_bytes) лимиты чтения снимка из env (fail-closed)."""
    env_map = os.environ if env is None else env
    ttl = DEFAULT_SNAPSHOT_TTL_S
    raw_ttl = env_map.get(SNAPSHOT_TTL_ENV)
    if raw_ttl is not None and raw_ttl.strip():
        try:
            parsed_ttl = float(raw_ttl.strip())
            if parsed_ttl > 0:
                ttl = parsed_ttl
        except ValueError:
            pass
    max_bytes = DEFAULT_SNAPSHOT_MAX_BYTES
    raw_max = env_map.get(SNAPSHOT_MAX_BYTES_ENV)
    if raw_max is not None and raw_max.strip():
        try:
            parsed_max = int(raw_max.strip())
            if parsed_max > 0:
                max_bytes = parsed_max
        except ValueError:
            pass
    return (ttl, max_bytes)


ConfigPathSource = Literal[
    "agy_dynamic_config", "agy_default_config", "legacy_dynamic_config", "none"
]
FlagValueSource = Literal[
    "agy_dynamic_config",
    "agy_default_config",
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
    selected_path: str,
    reader: SnapshotReader | None,
) -> tuple[Mapping[str, object] | None, str | None]:
    """Прочитать снимок dynamic_config; лимит размера применяет _read_agy_snapshot."""
    try:
        expanded = Path(selected_path).expanduser()
        if reader is None:
            fd = os.open(expanded, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as stream:
                raw_loaded: object = json.load(stream)  # pyright: ignore[reportAny]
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


def _parse_positive_cap(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    if isinstance(raw, str) and not raw.strip().isdecimal():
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


def _resolve_turn_max_calls(
    snapshot: Mapping[str, object] | None, env: Mapping[str, str], safe_default: int
) -> int:
    if snapshot is not None and AGY_MAX_TOOL_CALLS_ENV in snapshot:
        parsed = _parse_positive_cap(snapshot[AGY_MAX_TOOL_CALLS_ENV])
        if parsed is not None:
            return parsed
    parsed_env = _parse_positive_cap(_nonempty_str(env.get(AGY_MAX_TOOL_CALLS_ENV)))
    return (
        _parse_positive_cap(safe_default) or DEFAULT_AGY_MAX_TOOL_CALLS
        if parsed_env is None
        else parsed_env
    )


def select_agy_config_path(
    environ: Mapping[str, str] | None = None,
    *,
    default_path: str | Path | None = None,
    allow_legacy_hub: bool = False,
) -> tuple[str | None, ConfigPathSource]:
    """Select AGY configuration; hub fallback requires explicit legacy opt-in."""
    env = os.environ if environ is None else environ
    if (explicit := _nonempty_str(env.get(AGY_DYNAMIC_CONFIG_ENV))) is not None:
        return (explicit, "agy_dynamic_config")
    candidate = default_path
    if candidate is None and ("HOME" in env or environ is None):
        home = Path(env["HOME"]) if "HOME" in env else Path.home()
        candidate = resolve_agy_dynamic_config_path(
            home / ".dsh/bridges/agy-bridge", env
        )
    if candidate is not None and str(candidate):
        try:
            expanded = Path(candidate).expanduser()
            if os.path.lexists(expanded):
                return (str(expanded), "agy_default_config")
        except (OSError, RuntimeError):
            pass
    if allow_legacy_hub and (hub := _nonempty_str(env.get(HUB_DYNAMIC_CONFIG_ENV))):
        return (hub, "legacy_dynamic_config")
    return (None, "none")


def _read_agy_snapshot(
    env: Mapping[str, str] | None,
    default_path: str | Path | None,
    reader: SnapshotReader | None,
) -> tuple[Mapping[str, object] | None, AgyConfigOrigin, str | None]:
    """Прочитать AGY snapshot один раз за TTL по stat-подписи файла."""
    selected, source = select_agy_config_path(
        env, default_path=default_path, allow_legacy_hub=False
    )
    origin = AgyConfigOrigin(selected, source)
    if selected is None:
        return (None, origin, None)
    if reader is not None:
        snapshot, error = _load_snapshot_mapping(selected, reader)
        return (snapshot, origin, error)
    _, max_bytes = snapshot_read_limits(env)
    try:
        st = Path(selected).expanduser().stat()
        if st.st_size > max_bytes:
            logging.getLogger(__name__).warning(
                "agy_flag_config snapshot size cap: path=%s size=%d max=%d",
                selected,
                st.st_size,
                max_bytes,
            )
            return (None, origin, f"SnapshotSizeCap: {st.st_size} > {max_bytes}")
    except (OSError, RuntimeError):
        pass
    snapshot, error = _load_snapshot_mapping(selected, reader)
    return (snapshot, origin, error)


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
    snapshot, origin, error = _read_agy_snapshot(env, None, reader)
    if error is not None:
        return AgyFlagResolution(False, "corrupt_fallback", origin.selected_path, error)
    return resolve_agy_bool_flag(
        key, default=default, env=env, snapshot=snapshot, origin=origin
    )


def read_agy_flag_bool(
    first: Mapping[str, str] | str | None = None,
    key: str = "",
    default: bool = False,
    env: Mapping[str, str] | None = None,
    *,
    reader: SnapshotReader | None = None,
) -> bool:
    """Вернуть итоговое булево значение флага AGY для тонких фасадов."""
    if isinstance(first, Mapping):
        return load_agy_bool_flag(key, default=default, env=first, reader=reader).value
    actual_key: str = first if isinstance(first, str) else key
    return load_agy_bool_flag(actual_key, default=default, env=env, reader=reader).value


def load_agy_turn_flags(
    default_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    default_max_calls: int = DEFAULT_AGY_MAX_TOOL_CALLS,
    reader: SnapshotReader | None = None,
) -> AgyTurnConfigSnapshot:
    """Прочитать AGY snapshot один раз за ход _ToolTurn без fallback на hub."""
    env_map = os.environ if env is None else env
    snapshot, origin, error = _read_agy_snapshot(env, default_path, reader)
    max_calls = _resolve_turn_max_calls(snapshot, env_map, default_max_calls)
    if error is not None:
        return AgyTurnConfigSnapshot(max_calls, False, False, False)
    cap, post, repair = (
        resolve_agy_bool_flag(k, env=env_map, snapshot=snapshot, origin=origin).value
        for k in _TURN_FLAG_KEYS
    )
    return AgyTurnConfigSnapshot(max_calls, cap, post, repair)


def resolve_resilience_config_path(
    env: Mapping[str, str] | None = None, *, agy_scoped: bool = False
) -> str:
    """Вернуть путь dynamic_config для контура устойчивости AGY или общего hub."""
    if agy_scoped:
        return select_agy_config_path(env, allow_legacy_hub=False)[0] or ""
    env_map = os.environ if env is None else env
    return _nonempty_str(env_map.get(HUB_DYNAMIC_CONFIG_ENV)) or ""


def read_agy_max_tool_calls_from_env(
    env: Mapping[str, str] | None = None,
    *,
    default: int = DEFAULT_AGY_MAX_TOOL_CALLS,
    default_path: str | Path | None = None,
    reader: SnapshotReader | None = None,
) -> int:
    """Resolve snapshot -> env -> default with one AGY-only snapshot read."""
    env_map = os.environ if env is None else env
    snapshot, _, _ = _read_agy_snapshot(env, default_path, reader)
    return _resolve_turn_max_calls(snapshot, env_map, default)
