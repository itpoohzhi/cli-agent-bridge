"""Restartless agy tool-call budget: dynamic configuration, environment, default."""
# pyright: strict

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from core.agy_dynamic_config_path import resolve_agy_dynamic_config_path
from core.recovery_flags import load_config

KEY_AGY_MAX_TOOL_CALLS = "AGY_MAX_TOOL_CALLS"
"""Shared key in dynamic configuration and environment."""
DEFAULT_AGY_MAX_TOOL_CALLS = 64
"""Backward-compatible budget when no valid override exists."""
MIN_AGY_MAX_TOOL_CALLS = 1
"""Smallest useful positive per-turn tool-call budget."""
MAX_AGY_MAX_TOOL_CALLS = 512
"""Eight times the baseline: allows 128/256 batches while bounding fan-out/memory."""


def _positive_limit(raw: object) -> int | None:
    """Reject non-integers/nonpositive values and clamp positive budgets."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return min(value, MAX_AGY_MAX_TOOL_CALLS) if value >= MIN_AGY_MAX_TOOL_CALLS else None


def read_agy_max_tool_calls_with_source(
    config_path: Path | None = None,
    *,
    default_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Read a fresh budget with precedence dynamic > env > default."""
    environment = os.environ if environ is None else environ
    root = Path(__file__).resolve().parents[1] if default_root is None else default_root
    path = config_path if config_path is not None else resolve_agy_dynamic_config_path(root, env=environment)
    config = load_config(path)
    dynamic = _positive_limit(config.get(KEY_AGY_MAX_TOOL_CALLS)) if isinstance(config, dict) else None
    if dynamic is not None:
        return dynamic, "dynamic"
    env_limit = _positive_limit(environment.get(KEY_AGY_MAX_TOOL_CALLS))
    if env_limit is not None:
        return env_limit, "env"
    return DEFAULT_AGY_MAX_TOOL_CALLS, "default"


def read_agy_max_tool_calls(
    config_path: Path | None = None,
    *,
    default_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Return the effective per-turn budget, reloading configuration each time."""
    return read_agy_max_tool_calls_with_source(
        config_path, default_root=default_root, environ=environ
    )[0]
