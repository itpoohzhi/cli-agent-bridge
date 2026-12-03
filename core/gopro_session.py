"""Детерминированный вывод идентификатора сессии GoPro (строгие 4 уровня).

Порядок выбора зафиксирован контрактом карты W1-B и не зависит от вендора
клиента:

1. ``zc``  — Zero-Canon: случайный ``bridge-zc-<hex>`` на каждый запрос;
   клиентские ``X-Session-ID`` и ``prompt_cache_key`` полностью игнорируются,
   режим разрешён только для аттестованных маршрутов (fail-closed).
2. ``x``   — явный клиентский ``X-Session-ID`` -> ``bridge-x-<sha256>``.
3. ``k``   — клиентский ``prompt_cache_key`` -> ``bridge-k-<sha256>``;
   поле вырезается из тела и наружу не уходит.
4. ``pfx`` — устойчивый префикс диалога -> ``bridge-pfx-<sha256>`` над
   каноническим JSON (модель, tools, ведущий system/developer, якорь).

Длина дайджеста, лимит длины ``X-Request-ID`` и якорь сессии берутся из SSOT
``core/gopro_limits.py`` (Gate 15/16): численных «дефолтов в коде» нет.
Модуль полностью чистый: без сети, без чтения окружения, без логирования.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, NotRequired, TypedDict, Unpack, cast

from core.gopro_limits import GoProLimits

__all__ = [
    "REQUEST_ID_HEADER",
    "SESSION_CLASS_HEADER",
    "SESSION_ID_HEADER",
    "GoProSessionError",
    "SessionContext",
    "derive_session",
]

SESSION_ID_HEADER: Final[str] = "X-Session-ID"
REQUEST_ID_HEADER: Final[str] = "X-Request-ID"
SESSION_CLASS_HEADER: Final[str] = "X-Bridge-Session-Class"

# Протокольный потолок длины X-Session-ID у GoPro (Gate 4): префикс + дайджест
# обязаны укладываться в 64 символа, иначе запрос отклоняется fail-closed.
_SESSION_ID_MAX_LEN: Final[int] = 64

_ZC_PREFIX: Final[str] = "bridge-zc-"
_X_PREFIX: Final[str] = "bridge-x-"
_K_PREFIX: Final[str] = "bridge-k-"
_PFX_PREFIX: Final[str] = "bridge-pfx-"

_CLASS_ZC: Final[str] = "zc"
_CLASS_X: Final[str] = "x"
_CLASS_K: Final[str] = "k"
_CLASS_PFX: Final[str] = "pfx"

_ANCHOR_FIRST_USER: Final[str] = "first_user"
_LEADING_ROLES: Final[frozenset[str]] = frozenset({"system", "developer"})
_USER_ROLE: Final[str] = "user"

# Клиентские подсказки кэша и служебная аттестация не форвардятся вверх.
_STRIPPED_BODY_KEYS: Final[frozenset[str]] = frozenset({"prompt_cache_key", "attested"})
_ATTESTED_KEY: Final[str] = "attested"
_CACHE_KEY: Final[str] = "prompt_cache_key"

_REQUEST_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._-]+")


class GoProSessionError(ValueError):
    """Fail-closed отказ вывода сессии (неаттестованный Zero-Canon, длина ID)."""


@dataclass(frozen=True, slots=True)
class SessionContext:
    """Результат вывода сессии: ID, класс, request-id и очищенное тело."""

    session_id: str
    session_class: str
    request_id: str
    sanitized_body: dict[str, object]


def _header(headers: Mapping[str, object], name: str) -> str | None:
    """Возвращает непустое значение заголовка без учёта регистра имени."""
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() != lowered:
            continue
        if isinstance(value, str):
            text = value.strip()
            if text:
                return text
    return None


def _digest(text: str, limits: GoProLimits) -> str:
    """SHA-256 в hex, обрезанный до длины дайджеста из SSOT лимитов."""
    full = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return full[: limits.session_digest_hex_len]


def _random_hex(limits: GoProLimits) -> str:
    """Криптостойкий hex нужной длины (2 hex-символа на байт энтропии)."""
    nbytes = math.ceil(limits.session_digest_hex_len / 2)
    return secrets.token_hex(nbytes)[: limits.session_digest_hex_len]


def _canonical_json(payload: Mapping[str, object]) -> str:
    """Детерминированный JSON: сортировка ключей, плотные разделители."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _messages(body: Mapping[str, object]) -> list[object]:
    """Список сообщений истории либо пустой список (без мутаций тела)."""
    raw = body.get("messages")
    if isinstance(raw, list):
        return cast("list[object]", raw)
    return []


def _as_message(item: object) -> Mapping[str, object] | None:
    """Сужает элемент истории до mapping без промежуточных Unknown-типов."""
    if isinstance(item, Mapping):
        return cast("Mapping[str, object]", item)
    return None


def _role(message: Mapping[str, object]) -> str:
    """Роль сообщения либо пустая строка, если поле отсутствует/нестроковое."""
    value = message.get("role")
    return value if isinstance(value, str) else ""


def _content_text(message: Mapping[str, object]) -> str:
    """Текст сообщения: строка либо склейка текстовых частей мультимодальности."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in cast("list[object]", content):
            if isinstance(item, str):
                parts.append(item)
                continue
            part = _as_message(item)
            if part is None:
                continue
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
        return "\n".join(parts)
    return ""


def _leading_system(messages: list[object]) -> str | None:
    """Ведущее system/developer сообщение (только первое в истории)."""
    if not messages:
        return None
    first = _as_message(messages[0])
    if first is None or _role(first) not in _LEADING_ROLES:
        return None
    return _content_text(first)


def _anchor_text(messages: list[object], limits: GoProLimits) -> str | None:
    """Якорь префикса из SSOT: first_user либо первое не-системное сообщение."""
    first_user_only = limits.session_anchor == _ANCHOR_FIRST_USER
    for item in messages:
        message = _as_message(item)
        if message is None:
            continue
        role = _role(message)
        if first_user_only:
            if role == _USER_ROLE:
                return _content_text(message)
        elif role not in _LEADING_ROLES:
            return _content_text(message)
    return None


def _prefix_payload(
    body: Mapping[str, object], upstream_model: str, limits: GoProLimits
) -> dict[str, object]:
    """Стабильная основа префикс-сессии: модель, tools, ведущий system, якорь."""
    messages = _messages(body)
    return {
        "upstream_model": upstream_model,
        "tools": body.get("tools"),
        "leading_system_or_developer": _leading_system(messages),
        "first_non_system": _anchor_text(messages, limits),
    }


def _request_id(headers: Mapping[str, object], limits: GoProLimits) -> str:
    """Валидирует клиентский X-Request-ID либо генерирует собственный."""
    candidate = _header(headers, REQUEST_ID_HEADER)
    if (
        candidate is not None
        and len(candidate) <= limits.request_id_max_len
        and _REQUEST_ID_PATTERN.fullmatch(candidate) is not None
    ):
        return candidate
    return uuid.uuid4().hex[: limits.request_id_max_len]


def _sanitized_body(body: Mapping[str, object]) -> dict[str, object]:
    """Копия тела без клиентских подсказок кэша и служебной аттестации."""
    result: dict[str, object] = {}
    for key, value in body.items():
        if key in _STRIPPED_BODY_KEYS:
            continue
        result[key] = value
    return result


def _body_attestation(body: Mapping[str, object]) -> bool:
    """Явный маркер аттестации в теле обязан быть строго True (если задан)."""
    if _ATTESTED_KEY not in body:
        return True
    return body[_ATTESTED_KEY] is True


def _ensure_length(session_id: str) -> None:
    """Fail-closed проверка протокольного потолка длины X-Session-ID."""
    if len(session_id) > _SESSION_ID_MAX_LEN:
        raise GoProSessionError("gopro_session: X-Session-ID длиннее допустимого")


class SessionPolicy(TypedDict):
    """Параметры политики вывода сессии (Zero-Canon и аттестация маршрута)."""

    zero_canon: bool
    attested: NotRequired[bool]


def _regular_session(
    headers: Mapping[str, object], body: Mapping[str, object],
    upstream_model: str, limits: GoProLimits,
) -> tuple[str, str]:
    """Выбор обычной сессии по строгому порядку x -> k -> pfx."""
    explicit = _header(headers, SESSION_ID_HEADER)
    if explicit is not None:
        return _X_PREFIX + _digest(explicit, limits), _CLASS_X
    cache_key = body.get(_CACHE_KEY)
    if isinstance(cache_key, str) and cache_key.strip():
        return _K_PREFIX + _digest(cache_key.strip(), limits), _CLASS_K
    payload = _prefix_payload(body, upstream_model, limits)
    return _PFX_PREFIX + _digest(_canonical_json(payload), limits), _CLASS_PFX


def derive_session(
    headers: Mapping[str, object],
    body: Mapping[str, object],
    upstream_model: str,
    limits: GoProLimits,
    **policy: Unpack[SessionPolicy],
) -> SessionContext:
    """Выводит сессию по строгому порядку zc -> x -> k -> pfx."""
    request_id = _request_id(headers, limits)
    sanitized = _sanitized_body(body)
    zero_canon = policy["zero_canon"]
    attested = policy.get("attested", True)
    if zero_canon:
        if attested is not True or not _body_attestation(body):
            raise GoProSessionError("gopro_session: Zero-Canon запрещён без аттестации")
        session_id, session_class = _ZC_PREFIX + _random_hex(limits), _CLASS_ZC
    else:
        session_id, session_class = _regular_session(headers, body, upstream_model, limits)
    _ensure_length(session_id)
    return SessionContext(
        session_id=session_id, session_class=session_class,
        request_id=request_id, sanitized_body=sanitized,
    )
