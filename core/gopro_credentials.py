"""Приватная загрузка учётных данных GoPro строго в память (AD-006).

Файл ``.env`` читается только в RAM: ``os.environ`` не мутирует, секреты не
попадают в логи, тексты ошибок и окружение дочерних процессов. Из окружения
берутся лишь путь к файлу и имя профиля — никогда сами учётные данные.
Все имена переменных и путь по умолчанию приходят из ``GoProLimits`` (SSOT).
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import final, override
from urllib.parse import urlsplit

from core.gopro_limits import GoProLimits
from core.url_origin_policy import remote_https_origin_valid

__all__ = [
    "CREDENTIAL_NOT_READY",
    "GoProCredentials",
    "check_readiness",
    "load_gopro_credentials",
    "redact_auth_text",
]

CREDENTIAL_NOT_READY = "credential_not_ready"
_PROFILES = ("prod", "ift")
_REDACTED = "***"
_HTTPS_PORT = 443  # протокольный порт схемы https, не эксплуатационный порог
_AUTH_TOKEN_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")


def redact_auth_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Маскирует Bearer/Basic-значения и известные секреты в любой диагностике."""
    result = _AUTH_TOKEN_RE.sub(r"\1 " + _REDACTED, text)
    for secret in secrets:
        if secret:
            result = result.replace(secret, _REDACTED)
    return result


@final
@dataclass(frozen=True, slots=True, repr=False)
class GoProCredentials:
    """Замороженные учётные данные профиля; repr/str не раскрывают секретов."""

    profile: str
    base_url: str
    client_id: str
    client_secret: str

    def is_ready(self) -> bool:
        """Локальная полнота набора без каких-либо сетевых вызовов."""
        return bool(self.base_url and self.client_id and self.client_secret)

    def basic_authorization(self) -> str:
        """Значение Authorization для POST /v1/token (никогда не логировать)."""
        pair = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        return "Basic " + base64.b64encode(pair).decode("ascii")

    def secrets(self) -> tuple[str, ...]:
        """Значения, подлежащие маскированию в сообщениях об ошибках."""
        return (self.client_id, self.client_secret)

    @override
    def __repr__(self) -> str:
        return f"GoProCredentials(profile={self.profile!r}, ready={self.is_ready()})"

    @override
    def __str__(self) -> str:
        return self.__repr__()


def _unquote(value: str) -> str:
    """Снимает обрамляющие кавычки, сохраняя содержимое секрета байт в байт."""
    text = value.strip()
    for quote in ("'", '"'):
        if text.startswith(quote) and text.endswith(quote) and text != quote:
            return text[1:-1]
    return text


def _env_pairs(path: str) -> dict[str, str]:
    """Читает .env в память; отсутствие или сбой файла даёт пустой набор."""
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    pairs: dict[str, str] = {}
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if item.startswith("export "):
            item = item[len("export ") :].strip()
        name, separator, value = item.partition("=")
        if separator and name.strip():
            pairs[name.strip()] = _unquote(value)
    return pairs


def _base_url_allowed(url: str, entries: Sequence[Mapping[str, object]]) -> bool:
    """Сверяет origin с allow_base_url манифеста; пустой список — отказ."""
    if not url or not remote_https_origin_valid(url):
        return False
    parts = urlsplit(url)
    if parts.path.strip("/"):
        return False
    port = _HTTPS_PORT if parts.port is None else parts.port
    return any(
        entry.get("scheme") == parts.scheme
        and entry.get("host") == parts.hostname
        and entry.get("port", _HTTPS_PORT) == port
        for entry in entries
    )


def _first_present(pairs: Mapping[str, str], keys: Sequence[str]) -> str:
    """Возвращает первое непустое значение по приоритетному списку ключей."""
    for key in keys:
        value = pairs.get(key)
        if value:
            return value
    return ""


def load_gopro_credentials(
    limits: GoProLimits,
    allow_base_url: Sequence[Mapping[str, object]],
    *,
    env: Mapping[str, str] | None = None,
) -> GoProCredentials:
    """Собирает набор профиля prod|ift; неразрешённый base_url обнуляется."""
    source = os.environ if env is None else env
    raw_profile = source.get(limits.profile_env, "") or limits.default_profile
    profile = raw_profile.strip().lower()
    if profile not in _PROFILES:
        profile = limits.default_profile
    pairs = _env_pairs(source.get(limits.env_file_env, "") or limits.default_env_file)
    suffix = profile.upper()
    client_id = _first_present(pairs, ("GIGACHAT_CORP_USER", "GIGACHAT_CORP_CLIENT_ID"))
    client_secret = _first_present(
        pairs,
        (f"GIGACHAT_CORP_{suffix}_PASS", "GIGACHAT_CORP_CLIENT_SECRET", "GIGACHAT_CORP_SECRET"),
    )
    base_url = _first_present(
        pairs, (f"GIGACHAT_CORP_{suffix}_URL", "GIGACHAT_CORP_URL")
    ).rstrip("/")
    if not _base_url_allowed(base_url, allow_base_url):
        base_url = ""
    return GoProCredentials(
        profile=profile,
        base_url=base_url,
        client_id=client_id.strip(),
        client_secret=client_secret.strip(),
    )


def check_readiness(credentials: GoProCredentials | None) -> tuple[str, ...]:
    """Готовность без сети: предупреждение credential_not_ready либо пусто."""
    if credentials is None or not credentials.is_ready():
        return (CREDENTIAL_NOT_READY,)
    return ()
