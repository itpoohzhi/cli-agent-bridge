from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from .contracts import RuntimeStateConfig

_ENV_KEYS: Mapping[str, str] = {
    "enabled": "BRIDGE_RUNTIME_STATE_ENABLED",
    "root": "BRIDGE_RUNTIME_STATE_ROOT",
    "mode": "BRIDGE_RUNTIME_STATE_MODE",
    "snapshot_rw": "BRIDGE_RUNTIME_STATE_SNAPSHOT_RW",
}
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


def _default_launch_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _config_path(env: Mapping[str, str]) -> tuple[Path, bool]:
    explicit = env.get("BRIDGE_RUNTIME_STATE_CONFIG")
    if explicit is not None:
        return Path(explicit), True
    config_home = env.get("XDG_CONFIG_HOME")
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "agy-launch" / "runtime-state.json", False


def _read_config(env: Mapping[str, str]) -> tuple[Mapping[str, object], str]:
    path, explicit = _config_path(env)
    try:
        payload = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if explicit:
            raise ValueError(f"Runtime state config does not exist: {path}") from exc
        return {}, "default"
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read runtime state config: {path}") from exc
    try:
        decoded = cast(object, json.loads(payload))
    except ValueError as exc:
        raise ValueError(f"Invalid runtime state config JSON: {path}") from exc
    if not isinstance(decoded, dict):
        raise ValueError("Runtime state config must be a JSON object")
    return cast(dict[str, object], decoded), "file"


def _parse_bool(value: object, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(f"{field} must be a boolean or a recognized boolean string")


def _parse_root(value: object) -> Path:
    if isinstance(value, Path):
        return value
    if isinstance(value, str):
        return Path(value)
    raise ValueError("Runtime state root must be a path string")


def _parse_mode(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Runtime state mode must be a string")
    return value


def _validate(config: RuntimeStateConfig) -> None:
    if not config.enabled:
        return
    root = config.root
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise ValueError("Enabled runtime state requires a safe absolute root")
    if config.snapshot_rw:
        raise ValueError("Writable runtime state snapshots are unsupported")
    if config.mode != "live":
        raise ValueError("Enabled runtime state requires mode 'live'")


def load_runtime_state_config(
    env: Mapping[str, str] | None = None,
    *,
    launch_root: Path | None = None,
) -> RuntimeStateConfig:
    environment: Mapping[str, str] = os.environ if env is None else env
    file_values, source = _read_config(environment)
    base = _default_launch_root() if launch_root is None else launch_root
    values: dict[str, object] = {
        "enabled": False,
        "root": base / "runtime-state",
        "mode": "live",
        "snapshot_rw": False,
    }
    for field, variable in _ENV_KEYS.items():
        if variable in environment:
            values[field] = environment[variable]
            source = "env"
        elif field in file_values:
            values[field] = file_values[field]
    config = RuntimeStateConfig(
        enabled=_parse_bool(values["enabled"], "enabled"),
        root=_parse_root(values["root"]),
        mode=_parse_mode(values["mode"]),
        snapshot_rw=_parse_bool(values["snapshot_rw"], "snapshot_rw"),
        source=source,
    )
    _validate(config)
    return config
