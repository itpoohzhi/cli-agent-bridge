"""Явно включаемый расширенный предел NDJSON-кадра AGY (180 КиБ)."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final, cast

from core.bridge_v1_flags import (
    AgyConfigOrigin,
    resolve_agy_bool_flag,
    select_agy_config_path,
)
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES

__all__ = [
    "AGY_EXTENDED_FRAME_CLAMP_BYTES",
    "AGY_EXTENDED_FRAME_CLAMP_FLAG",
    "bounded_frame_ceiling",
    "effective_agy_frame_ceiling",
    "load_extended_frame_clamp_enabled",
    "resolve_extended_frame_clamp_enabled",
]

AGY_EXTENDED_FRAME_CLAMP_FLAG: Final[str] = "AGY_EXTENDED_FRAME_CLAMP_ENABLED"
# Живой замер: кадр 193 512 Б прошёл целиком, кадр 199 589 Б был усечён.
AGY_EXTENDED_FRAME_CLAMP_BYTES: Final[int] = 184_320
_MAX_CONFIG_BYTES: Final[int] = 1_048_576


def bounded_frame_ceiling(max_ceiling: int) -> int:
    """Удерживает запрошенный потолок между базовым и расширенным пределами."""
    return min(max(max_ceiling, HARD_FRAME_CLAMP_BYTES), AGY_EXTENDED_FRAME_CLAMP_BYTES)


def effective_agy_frame_ceiling(*, extended_enabled: bool = False) -> int:
    """Возвращает потолок кадра для текущего состояния флага."""
    return AGY_EXTENDED_FRAME_CLAMP_BYTES if extended_enabled else HARD_FRAME_CLAMP_BYTES


def resolve_extended_frame_clamp_enabled(
    snapshot: Mapping[str, object] | None,
    env: Mapping[str, str],
    *,
    origin: AgyConfigOrigin | None = None,
) -> bool:
    """Определяет состояние флага; без явного значения он выключен."""
    return resolve_agy_bool_flag(
        AGY_EXTENDED_FRAME_CLAMP_FLAG,
        default=False,
        env=env,
        snapshot=snapshot,
        origin=origin if origin is not None else AgyConfigOrigin(),
    ).value


def _read_config_snapshot(path: str | Path | None) -> dict[str, object] | None:
    """Читает JSON-объект из обычного файла, не следуя по символической ссылке."""
    if path is None:
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MAX_CONFIG_BYTES:
        return None
    payload = cast(object, json.loads(raw.decode("utf-8")))
    return cast(dict[str, object], payload) if isinstance(payload, dict) else None


def load_extended_frame_clamp_enabled(
    default_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Перечитывает флаг без перезапуска; любая ошибка оставляет базовый предел."""
    environ: Mapping[str, str] = os.environ if env is None else env
    try:
        selected, source = select_agy_config_path(environ, default_path=default_path, allow_legacy_hub=False)
        snapshot = _read_config_snapshot(selected)
        if snapshot is None:
            return False
        return resolve_extended_frame_clamp_enabled(
            snapshot,
            environ,
            origin=AgyConfigOrigin(selected_path=selected, path_source=source),
        )
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return False
