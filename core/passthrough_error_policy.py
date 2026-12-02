"""Чистая политика извлечения ошибок из чанков потокового ответа."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def stream_error_info(error: Any) -> tuple[str, str]:
    """Возвращает код и сообщение потоковой ошибки произвольной формы."""
    if isinstance(error, Mapping):
        code = str(error.get("code") or error.get("type") or "upstream_stream_error")
        return code, str(error.get("message") or error)
    return "upstream_stream_error", str(error)


def extract_stream_chunk_error(
    chunk: Mapping[str, Any],
) -> tuple[str, str] | None:
    """Возвращает код и сообщение ошибки независимо от наличия ``choices``."""
    if (error := chunk.get("error")) is None:
        return None
    return stream_error_info(error)
