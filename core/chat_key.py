"""Единый источник правды о ключе чата/кэша (`prompt_cache_key`) для всех мостов.

Чистый модуль: никакого I/O и логирования. Ключ никогда не попадает в argv или
путь процесса — наружу для хранения и корреляции отдаётся только `digest`
(sha256).

Контракт: один контракт маршрута (invalid → nokey, без 400) и два профиля
валидности (strict/lenient); lenient применяется только к muse и фасаду как
обратная совместимость.

Невалидный ключ (передан, но не подходит) помечается `invalid=True`, маршрут
`nokey`, а во ВСЕХ мостах запрос обслуживается как без ключа — никакого `400`.
Ключ — вспомогательный сигнал (кэш/корреляция), его порча не должна создавать
новый режим отказа доступности.

`prompt_cache_key` по OpenAI-семантике — аффинность кэша префикса, его штатно
шарят между разными чатами. Поэтому он НЕ идентичность чата: там, где ключ
становится идентичностью сессии (agy), используется набор `SOURCES_SESSION_ID`
без `prompt_cache_key`. Именованные наборы источников:
- `SOURCES_DEFAULT` — явные chat-id, затем `prompt_cache_key` (корреляция/лог:
  claude-p, opencode-zen);
- `SOURCES_SESSION_ID` — только явные chat-id (agy: идентичность горячей сессии);
- `SOURCES_CACHE_KEY_ONLY` — только `prompt_cache_key` (осознанное исключение:
  фасад и muse читали только его и до унификации; расширять нельзя — сменится
  идентичность сессии существующих клиентов).

Первый переданный (не `None`) источник решает окончательно — невалидный
приоритетный источник не даёт fallback на другой чат.

Нормализация: в строгом режиме значение и `digest` считаются от `strip()`-значения
(`"k"` и `" k "` — один ключ во всех мостах). Режим `lenient=True` — профиль
обратной совместимости для фасада DSH и muse (только они): значение берётся как
есть, невалиден только не-`str`, пустой, длиннее предела или с суррогатами.
Muse до унификации принимал любую непустую строку без предела длины, поэтому
передаёт `max_len=NO_MAX_LEN` (иначе длинный ключ сменил бы идентичность сессии).
"""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.canonical_hash import canonical_str, domain_hash, has_lone_surrogate
from core.hash_dual_run import compute_dual_digest

# Имя переменной окружения и безопасное значение по умолчанию (прежний предел фасада).
ENV_KEY_MAX_LEN = "BRIDGE_CHAT_KEY_MAX_LEN"
DEFAULT_KEY_MAX_LEN = 512

SRC_PROMPT_CACHE_KEY = "prompt_cache_key"
SRC_HEADER_CHAT_ID = "x-dsh-chat-id"
SRC_HEADER_SESSION_ID = "x-session-id"
SRC_EXTRA_CHAT_ID = "extra.chat_id"
SRC_REQ_CHAT_ID = "req.chat_id"

SOURCES_SESSION_ID: tuple[str, ...] = (
    SRC_HEADER_CHAT_ID,
    SRC_HEADER_SESSION_ID,
    SRC_EXTRA_CHAT_ID,
    SRC_REQ_CHAT_ID,
)
SOURCES_DEFAULT: tuple[str, ...] = SOURCES_SESSION_ID + (SRC_PROMPT_CACHE_KEY,)
SOURCES_CACHE_KEY_ONLY: tuple[str, ...] = (SRC_PROMPT_CACHE_KEY,)
DEFAULT_SOURCES = SOURCES_DEFAULT

# Снятие предела длины ключа (muse: прежнее поведение без предела).
NO_MAX_LEN = sys.maxsize

ROUTE_KEYED = "keyed"
ROUTE_NOKEY = "nokey"


def key_max_len() -> int:
    """Предел длины ключа из env; не целое или <= 0 — значение по умолчанию."""
    raw = os.environ.get(ENV_KEY_MAX_LEN)
    if raw is None:
        return DEFAULT_KEY_MAX_LEN
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_KEY_MAX_LEN
    return value if value > 0 else DEFAULT_KEY_MAX_LEN


@dataclass(frozen=True)
class ChatKey:
    """Результат разбора ключа чата."""

    keyed: bool
    route: str
    value: str
    digest: str
    invalid: bool
    source: str = ""
    canon_digest: str = field(default="", compare=False, hash=False)
    canon_version: str = field(default="", compare=False, hash=False)
    legacy_digest: str = field(default="", compare=False, hash=False)


def digest_of(value: str, namespace: str = "") -> str:
    """sha256 (hex) ключа; непустой `namespace` входит в материал как `ns\\0key`."""
    material = f"{namespace}\0{value}" if namespace else value
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def canonical_digest_of(value: str, namespace: str = "") -> str:
    """`canon-bridge/v1` доменный sha256 (64-hex) ключа чата."""
    return domain_hash("chat_key", {"namespace": namespace, "value": value})


def _has_surrogate(value: str) -> bool:
    return has_lone_surrogate(value)


def _is_valid(value: object, max_len: int, lenient: bool) -> bool:
    if not isinstance(value, str) or not value or len(value) > max_len:
        return False
    if lenient:
        return not _has_surrogate(value)
    if not value.strip():
        return False
    return not any(ord(c) < 32 or ord(c) == 127 for c in value) and not _has_surrogate(
        value
    )


def _header(headers: Mapping[Any, Any] | None, name: str) -> object:
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    # Обычный dict без регистронезависимого поиска (у http.server Message он есть).
    for key in headers:
        if isinstance(key, str) and key.lower() == name:
            return headers[key]
    return None


_HDR_OK = "ok"
_HDR_ABSENT = "absent"
_HDR_INVALID = "invalid"
_BODY_SOURCES = (SRC_PROMPT_CACHE_KEY, SRC_EXTRA_CHAT_ID, SRC_REQ_CHAT_ID)


def _get_all_values(headers: object, name: str) -> list[object] | None:
    """Все значения из `get_all(name)`; `None`, если контейнер их не отдает."""
    getter = getattr(headers, "get_all", None)
    if not callable(getter):
        return None
    raw = getter(name)
    if not isinstance(raw, (list, tuple)):
        return None
    return list(raw)


def _header_values(headers: Mapping[Any, Any] | None, name: str) -> list[object]:
    """Все значения заголовка `name`: имя без учета регистра, значения как есть."""
    if headers is None:
        return []
    collected = _get_all_values(headers, name)
    if collected is None:
        target = name.lower()
        collected = [
            headers[key]
            for key in headers
            if isinstance(key, str) and key.lower() == target
        ]
    return [item for item in collected if item is not None]


def _resolve_header_candidate(
    headers: Mapping[Any, Any] | None, name: str, limit: int, lenient: bool
) -> tuple[str, str | None]:
    """Статус и значение заголовка; конфликт дубликатов — invalid."""
    values = _header_values(headers, name)
    if not values:
        return (_HDR_ABSENT, None)
    normalized: list[str] = []
    for raw in values:
        if not _is_valid(raw, limit, lenient):
            return (_HDR_INVALID, None)
        normalized.append(str(raw) if lenient else str(raw).strip())
    first = normalized[0]
    if any(other != first for other in normalized[1:]):
        return (_HDR_INVALID, None)
    return (_HDR_OK, first)


def _keyed_chat_key(value: str, namespace: str, source: str) -> ChatKey:
    """ChatKey для валидного значения источника."""
    dual = compute_dual_digest(
        "chat_key",
        {"namespace": namespace, "value": value},
        lambda: digest_of(value, namespace),
        legacy_equiv_fn=lambda: digest_of(
            canonical_str(value), canonical_str(namespace)
        ),
    )
    return ChatKey(
        True,
        ROUTE_KEYED,
        value,
        dual.active_digest,
        False,
        source,
        dual.canon_digest,
        dual.canon_version,
        dual.legacy_digest,
    )


def _pick(
    source: str,
    req: Mapping[Any, Any],
    headers: Mapping[Any, Any] | None,
    extra: Mapping[Any, Any] | None,
) -> object:
    if source == SRC_PROMPT_CACHE_KEY:
        return req.get("prompt_cache_key")
    if source == SRC_EXTRA_CHAT_ID:
        return None if extra is None else extra.get("chat_id")
    if source == SRC_REQ_CHAT_ID:
        return req.get("chat_id")
    return _header(headers, source)


def resolve_chat_key(
    req: Mapping[Any, Any] | None,
    headers: Mapping[Any, Any] | None = None,
    extra: Mapping[Any, Any] | None = None,
    *,
    namespace: str = "",
    sources: Sequence[str] = SOURCES_DEFAULT,
    lenient: bool = False,
    max_len: int | None = None,
) -> ChatKey:
    """Ключ чата запроса: первый переданный источник из `sources`.

    `sources` — один из именованных наборов (`SOURCES_*`); `namespace` входит
    в `digest` (фасад сохраняет прежний `sha256(ns\\0key)`); `lenient` — режим
    совместимости (фасад, muse; см. docstring модуля); `max_len` — явный предел
    длины вместо `BRIDGE_CHAT_KEY_MAX_LEN` (`NO_MAX_LEN` — без предела).
    """
    body: Mapping[Any, Any] = req if isinstance(req, Mapping) else {}
    limit = key_max_len() if max_len is None else max_len
    for source in sources:
        if source in _BODY_SOURCES:
            raw = _pick(source, body, headers, extra)
            if raw is None:
                continue
            if not _is_valid(raw, limit, lenient):
                return ChatKey(False, ROUTE_NOKEY, "", "", True, source)
            return _keyed_chat_key(
                str(raw) if lenient else str(raw).strip(), namespace, source
            )
        status, candidate = _resolve_header_candidate(
            headers, source, limit, lenient
        )
        if status == _HDR_ABSENT:
            continue
        if status != _HDR_OK or candidate is None:
            return ChatKey(False, ROUTE_NOKEY, "", "", True, source)
        return _keyed_chat_key(candidate, namespace, source)
    return ChatKey(False, ROUTE_NOKEY, "", "", False, "")
