"""Безопасная атрибуция отдельной попытки маршрутизации."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass, replace
from typing import Final

SLOT_HMAC_KEY_ENV: Final[str] = "BRIDGE_SLOT_HMAC_KEY"
SECRET_PREFIXES: Final = ("sk-", "ghp_", "eyJ", "Bearer", "AIza", "xox", "ant-", "ya29")
_FOLDED_SECRET_PREFIXES = tuple(prefix.lower() for prefix in SECRET_PREFIXES)
_ID_RE = re.compile(r"[A-Za-z0-9._:/-]+")
_SLOT_REF_RE = re.compile(r"s_[0-9a-f]{16}")
# Резерв готовится при импорте: первый вызов не требует блокировки.
_PROCESS_SLOT_KEY = os.urandom(32)


@dataclass(frozen=True, slots=True)
class AttemptAttribution:
    """Поля попытки, разрешённые для структурированного журнала."""

    backend: str = "unknown"
    model: str = "unknown"
    request_id: str = "none"
    slot_ref: str = "none"
    provider: str = "unknown"
    transport: str = "unknown"


def make_slot_ref(
    raw_slot: str | None, *, trusted_owner: bool = False, hmac_key: bytes | None = None
) -> str:
    """Возвращает только HMAC-ссылку на слот доверенного владельца."""
    if not trusted_owner or not raw_slot:
        return "none"
    raw = str(raw_slot)
    if not raw.strip():
        return "none"
    key = hmac_key
    if key is None:
        configured = os.environ.get(SLOT_HMAC_KEY_ENV)
        key = configured.encode("utf-8") if configured else _PROCESS_SLOT_KEY
    digest = hmac.new(key, raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"s_{digest[:16]}"


def sanitize_id(
    value: str | None, *, default: str = "unknown", max_chars: int = 64
) -> str:
    """Принимает безопасный идентификатор целиком или возвращает замену."""
    if (
        not value
        or len(value) > max_chars
        or value.lower().startswith(_FOLDED_SECRET_PREFIXES)
        or _ID_RE.fullmatch(value) is None
    ):
        return default
    return value


def sanitize_slot_ref(value: str) -> str:
    """Проверяет уже вычисленную ссылку, не принимая исходный слот."""
    if value in ("none", "unknown") or _SLOT_REF_RE.fullmatch(value) is not None:
        return value
    return "unknown"


def build_attribution(
    *,
    backend: str | None = None,
    model: str | None = None,
    request_id: str | None = None,
    raw_slot: str | None = None,
    trusted_owner: bool = False,
    provider: str | None = None,
    transport: str | None = None,
    slot_ref: str | None = None,
    hmac_key: bytes | None = None,
) -> AttemptAttribution:
    """Нормализует поля, отдавая приоритет переданной ссылке на слот."""
    return AttemptAttribution(
        backend=sanitize_id(backend),
        model=sanitize_id(model),
        request_id=sanitize_id(request_id, default="none"),
        slot_ref=(
            sanitize_slot_ref(slot_ref)
            if slot_ref is not None
            else make_slot_ref(raw_slot, trusted_owner=trusted_owner, hmac_key=hmac_key)
        ),
        provider=sanitize_id(provider),
        transport=sanitize_id(transport),
    )


def clear_for_retry(attr: AttemptAttribution) -> AttemptAttribution:
    """Создаёт атрибуцию повтора без ссылки на слот прошлой попытки."""
    return replace(attr, slot_ref="none")
