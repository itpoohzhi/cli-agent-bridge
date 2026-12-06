"""Чистое извлечение безопасных метаданных аккаунта AGY без внешнего I/O."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

AGY_SLOT_HEADER = "X-Agy-Slot-Id"
_SAFE_ID_RE = re.compile(r"[a-zA-Z0-9._-]{1,64}")


def is_safe_agy_slot_id(raw: object) -> str | None:
    """Вернуть только безопасную неперсональную метку активного слота."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or value.lower() == "off" or "@" in value:
        return None
    return value if _SAFE_ID_RE.fullmatch(value) else None


def sanitize_agy_account_id(raw: object) -> str | None:
    """Вернуть идентификатор слота или псевдоним вместо email."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if value.lower() == "off":
        return None
    if "@" in value:
        digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
        return f"agy:{digest[:12]}"
    if _SAFE_ID_RE.fullmatch(value):
        return f"agy-slot:{value}"
    return None


def extract_agy_slot_header(headers: object) -> str | None:
    """Вернуть сырой безопасный slot из mapping или последовательности пар."""
    items_fn = getattr(headers, "items", None)
    if callable(items_fn):
        raw_entries = items_fn()
        if not isinstance(raw_entries, Iterable) or isinstance(raw_entries, (str, bytes, bytearray)):
            return None
        entries: Iterable[object] = raw_entries
    elif isinstance(headers, Iterable) and not isinstance(headers, (str, bytes, bytearray)):
        entries = headers
    else:
        return None
    for entry in entries:
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            continue
        key, value = entry
        if not isinstance(key, str) or key.lower() != AGY_SLOT_HEADER.lower():
            continue
        if isinstance(value, str) and sanitize_agy_account_id(value) is not None:
            return value.strip()
    return None


def capture_agy_slot_header(handler: Any, headers: object) -> str | None:
    """Сохранить upstream identity до фильтрации клиентских заголовков."""
    slot = extract_agy_slot_header(headers)
    if slot is not None and callable(meta_fn := getattr(handler, "_telemetry_meta", None)):
        meta_fn(agy_slot_id=slot)
    return slot


def get_agy_auth_metadata(
    meta: Mapping[str, Any] | None = None, headers: Any = None,
) -> tuple[str | None, str | None]:
    """Извлечь account_id и plan только из переданных метаданных и заголовка."""
    fields = meta if meta is not None else {}
    account_id = None
    for key in ("agy_account_id", "agy_slot_id"):
        account_id = sanitize_agy_account_id(fields.get(key))
        if account_id is not None:
            break
    if account_id is None:
        account_id = sanitize_agy_account_id(extract_agy_slot_header(headers))
    if account_id is None:
        return None, None
    raw_plan = fields.get("agy_plan")
    plan = raw_plan.strip() if isinstance(raw_plan, str) else ""
    return account_id, plan if _SAFE_ID_RE.fullmatch(plan) else "agy"


__all__ = [
    "AGY_SLOT_HEADER", "capture_agy_slot_header", "extract_agy_slot_header",
    "get_agy_auth_metadata", "is_safe_agy_slot_id", "sanitize_agy_account_id",
]
