"""Чистое извлечение безопасных метаданных аккаунта AGY без внешнего I/O."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

_SAFE_ID_RE = re.compile(r"[a-zA-Z0-9._-]{1,64}")


def sanitize_agy_account_id(raw: object) -> str | None:
    """Вернуть идентификатор слота или псевдоним вместо email."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if "@" in value:
        digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
        return f"agy:{digest[:12]}"
    if _SAFE_ID_RE.fullmatch(value):
        return f"agy-slot:{value}"
    return None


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
        getter = getattr(headers, "get", None)
        if callable(getter):
            account_id = sanitize_agy_account_id(getter("X-Agy-Slot-Id"))
    if account_id is None:
        return None, None
    raw_plan = fields.get("agy_plan")
    plan = raw_plan.strip() if isinstance(raw_plan, str) else ""
    return account_id, plan if _SAFE_ID_RE.fullmatch(plan) else "agy"


__all__ = ["get_agy_auth_metadata", "sanitize_agy_account_id"]
