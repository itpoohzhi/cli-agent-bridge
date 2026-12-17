"""Pure resolution of the agy-bridge dynamic configuration path."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

AGY_DYNAMIC_CONFIG_ENV = "AGY_BRIDGE_DYNAMIC_CONFIG_PATH"


def _nonempty(raw: str | None) -> str | None:
    return raw if raw is not None and raw.strip() else None


def resolve_agy_dynamic_config_path(
    default_root: Path,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve only the agy-specific override, otherwise root/dynamic_config.json."""
    environment = os.environ if env is None else env
    raw = _nonempty(environment.get(AGY_DYNAMIC_CONFIG_ENV))
    return Path(raw).expanduser() if raw is not None else default_root / "dynamic_config.json"


def resolve_agy_dynamic_config_env_str(env: Mapping[str, str] | None = None) -> str | None:
    """Return the agy-specific override, with the hub variable as a legacy fallback."""
    environment = os.environ if env is None else env
    return _nonempty(environment.get(AGY_DYNAMIC_CONFIG_ENV)) or _nonempty(
        environment.get("BRIDGE_DYNAMIC_CONFIG_PATH")
    )
