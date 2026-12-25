"""Ограниченное чтение и отпечаток dynamic_config.json AGY для resume разговоров.

Функция agy_resume_config_sha256 перенесена из core.agy_resume_policy:
вызывающий код должен импортировать её из этого модуля.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Final

from core.agy_flag_config import select_agy_config_path
from core.agy_snapshot_limits import snapshot_read_limits

_CHUNK_BYTES: Final = 65536


def _read_regular_file(path: Path, max_bytes: int) -> bytes | None:
    """Читает обычный файл не больше max_bytes без перехода по symlink; иначе None."""
    # O_NONBLOCK: открытие FIFO без writer не блокируется, затем отсекается по типу.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        buffer = bytearray()
        # Лишний байт сверх лимита выявляет рост файла после fstat.
        while len(buffer) <= max_bytes:
            chunk = os.read(fd, min(_CHUNK_BYTES, max_bytes - len(buffer) + 1))
            if not chunk:
                break
            buffer.extend(chunk)
        if len(buffer) > max_bytes:
            return None
        return bytes(buffer)
    finally:
        os.close(fd)


def agy_resume_config_sha256() -> str:
    """Возвращает sha256 выбранного dynamic_config.json AGY (без fallback на хаб) или ''."""
    try:
        path, _ = select_agy_config_path(allow_legacy_hub=False)
        if not path:
            return ""
        _, max_bytes = snapshot_read_limits()
        raw = _read_regular_file(Path(path).expanduser(), max_bytes)
    except (OSError, RuntimeError):
        return ""
    if raw is None:
        return ""
    return hashlib.sha256(raw).hexdigest()
