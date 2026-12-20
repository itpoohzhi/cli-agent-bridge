"""Лимиты чтения снимка AGY dynamic-config: TTL и размер (fail-closed, env-управляемые)."""

from __future__ import annotations

import os
import pathlib
from collections.abc import Mapping
from typing import Final

__all__ = (
    "SNAPSHOT_TTL_ENV",
    "SNAPSHOT_MAX_BYTES_ENV",
    "DEFAULT_SNAPSHOT_TTL_S",
    "DEFAULT_SNAPSHOT_MAX_BYTES",
    "snapshot_read_limits",
    "snapshot_size_error",
)

SNAPSHOT_TTL_ENV: Final[str] = "AGY_FLAG_CACHE_TTL_S"
SNAPSHOT_MAX_BYTES_ENV: Final[str] = "AGY_DYNAMIC_CONFIG_MAX_BYTES"
DEFAULT_SNAPSHOT_TTL_S: Final[float] = 1.0
DEFAULT_SNAPSHOT_MAX_BYTES: Final[int] = 65536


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


def snapshot_size_error(selected: str, max_bytes: int) -> str | None:
    """Вернуть диагностическую строку, если снимок больше лимита, иначе None."""
    try:
        size = pathlib.Path(selected).expanduser().stat().st_size
    except (OSError, RuntimeError):
        return None
    if size > max_bytes:
        return f"SnapshotSizeCap: {size} > {max_bytes}"
    return None
