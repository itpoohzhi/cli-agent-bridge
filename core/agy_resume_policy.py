"""Политика resume разговоров AGY: флаг и отпечаток конфигурации."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from core.agy_flag_config import read_agy_flag_bool, select_agy_config_path

AGY_RESUME_FLAG = "BRIDGE_AGY_CONVERSATION_RESUME_ENABLED"


def agy_resume_enabled() -> bool:
    """Читает флаг resume через единый резолвер AGY без кэша (default False)."""
    return read_agy_flag_bool(AGY_RESUME_FLAG, default=False)


def _read_regular_file(path: Path) -> bytes | None:
    """Читает обычный файл без перехода по symlink; иначе None."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def agy_resume_config_sha256() -> str:
    """Возвращает sha256 выбранного dynamic_config.json AGY (без fallback на хаб) или ''."""
    try:
        path, _ = select_agy_config_path(allow_legacy_hub=False)
        if not path:
            return ""
        raw = _read_regular_file(Path(path).expanduser())
    except (OSError, RuntimeError):
        return ""
    if raw is None:
        return ""
    return hashlib.sha256(raw).hexdigest()
