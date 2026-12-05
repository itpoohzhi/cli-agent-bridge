"""Извлечение безопасной детали ошибки GoPro (чистый модуль, без I/O)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import cast

from core.gopro_errors import scrub_secrets

__all__ = ["extract_upstream_error_detail"]


def _message(value: object) -> str:
    """Возвращает непустую строку без окружающих пробелов."""
    if not isinstance(value, str):
        return ""
    return value.strip()


def extract_upstream_error_detail(
    raw: bytes, *, extra_secrets: Sequence[str] = ()
) -> str:
    """Извлекает причину ошибки, схлопывает пробелы и маскирует секреты."""
    text = raw.decode("utf-8", errors="replace")
    try:
        parsed = cast("object", json.loads(text))
    except ValueError:
        detail = text
    else:
        detail = text
        if isinstance(parsed, Mapping):
            payload = cast("Mapping[str, object]", parsed)
            extracted = ""
            details = payload.get("error_details")
            if isinstance(details, Mapping):
                extracted = _message(
                    cast("Mapping[str, object]", details).get("user_message")
                )
            if not extracted:
                extracted = _message(payload.get("message"))
            if not extracted:
                error = payload.get("error")
                if isinstance(error, Mapping):
                    extracted = _message(
                        cast("Mapping[str, object]", error).get("message")
                    )
            if extracted:
                detail = extracted
    return scrub_secrets(" ".join(detail.split()), extra_secrets)
