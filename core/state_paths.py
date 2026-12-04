"""Единый резолвер каталога состояния без зависимостей от других модулей core."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional

DEFAULT_STATE_DIR = "~/work/cli-agent-bridge/state"


def resolve_state_dir(
    env: Optional[Mapping[str, str]] = None, *, fallback: Optional[Path] = None
) -> Path:
    """Явный BRIDGE_STATE_DIR имеет приоритет над fallback и общим дефолтом."""
    source = os.environ if env is None else env
    explicit = str(source.get("BRIDGE_STATE_DIR") or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    if fallback is not None:
        return Path(fallback)
    return Path(os.path.expanduser(DEFAULT_STATE_DIR))
