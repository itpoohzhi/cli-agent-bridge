"""Единая политика origin базовых URL passthrough-семейства (AD-002, без I/O)."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import cast, final
from urllib.parse import SplitResult, unquote, urlsplit

from core import backend_routing_models as _routing_models

PASSTHROUGH_FAMILY_KINDS = frozenset({"passthrough", "gigachat_gopro", "gigachat_gopro_openai"})
PORT_MIN, PORT_MAX = 1, 65535  # границы TCP-порта: протокольный инвариант, не порог
HTTPS_DEFAULT_PORT = 443  # стандартный порт протокола HTTPS (RFC 9110)
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
ALLOWLIST_DEFAULT_PATH_PREFIX = "/v1"
DEFAULT_BASE_URL_POLICY = re.compile(  # дефолт env BRIDGE_DEFAULT_BASE_URL_POLICY
    r"http://127\.0\.0\.1:([0-9]{1,5})(?:(?:/[a-z0-9._-]+)*/v1|/sg-[a-z0-9._-]+)").pattern


@final
class AllowlistPolicyError(ValueError):
    """Отказ политики allowlist; `slug`/`slugs` — коды класса I без пользовательских данных."""
    def __init__(self, slug: str, *, slugs: tuple[str, ...] = ()) -> None:
        super().__init__(slug)
        self.slug: str = slug
        self.slugs: tuple[str, ...] = slugs or (slug,)


def _safe_parts(url: str) -> SplitResult | None:
    """Разбор URL; None — плохой синтаксис, userinfo, query, fragment, порт вне границ."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    bad = parts.query or parts.fragment or parts.username or parts.password
    return None if bad else (parts if port is None or PORT_MIN <= port <= PORT_MAX else None)


def loopback_origin_valid(url: str) -> bool:
    """Loopback: http, 127.0.0.1/localhost, порт, каноничный URL и безопасный путь."""
    parts = _safe_parts(url)
    if parts is None or parts.port is None or parts.scheme != "http":
        return False
    return bool(parts.hostname in ("127.0.0.1", "localhost") and url == parts.geturl()
                and _routing_models.safe_path_segments(parts.path, unquote(parts.path)))


def remote_https_origin_valid(url: str) -> bool:
    """Удалённый origin: https с непустым хостом, без userinfo/query/fragment."""
    parts = _safe_parts(url)
    return parts is not None and parts.scheme == "https" and bool(parts.hostname)


def base_url_allowed(kind: str, url: str, *, remote_https_allowed: bool = False) -> bool:
    """Допуск URL вида шва: loopback + политика env либо явно разрешённый remote https."""
    if kind not in PASSTHROUGH_FAMILY_KINDS or not url:
        return False
    if loopback_origin_valid(url):
        policy = os.environ.get("BRIDGE_DEFAULT_BASE_URL_POLICY") or DEFAULT_BASE_URL_POLICY
        return bool(_routing_models.matches_url_policy(url, policy))
    return remote_https_allowed and remote_https_origin_valid(url)


def host_matches_allowlist(url: str, entries: Sequence[Mapping[str, object]]) -> bool:
    """Совпадение с записью allowlist; пустой список совпадений не даёт (fail-closed)."""
    if (parts := _safe_parts(url)) is None:
        return False
    effective_port = parts.port if parts.port is not None else (
        HTTPS_DEFAULT_PORT if parts.scheme == "https" else None)
    for entry in entries:
        prefix = str(entry.get("path_prefix", ALLOWLIST_DEFAULT_PATH_PREFIX)).rstrip("/")
        if (parts.scheme == entry.get("scheme", "http") and parts.hostname == entry.get("host")
                and effective_port == entry.get("port", 0)
                and (parts.path == prefix or parts.path.startswith(prefix + "/"))):
            return True
    return False


def _valid_port(port: object) -> int | None:
    """Порт в протокольном диапазоне TCP (bool исключён)."""
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    return port if PORT_MIN <= port <= PORT_MAX else None


def _entry_parts(element: object) -> tuple[str, str, int, str]:
    """Разбирает и проверяет типы полей записи allowlist."""
    if not isinstance(element, Mapping):
        raise AllowlistPolicyError("provider_manifest_invalid")
    entry = cast("Mapping[str, object]", element)
    scheme, host = entry.get("scheme"), entry.get("host")
    port = _valid_port(entry.get("port"))
    prefix = entry.get("path_prefix", ALLOWLIST_DEFAULT_PATH_PREFIX)
    if scheme not in ("http", "https") or not isinstance(host, str) or not host:
        raise AllowlistPolicyError("provider_manifest_invalid")
    if port is None or not isinstance(prefix, str) or not prefix.startswith("/"):
        raise AllowlistPolicyError("provider_manifest_invalid")
    assert isinstance(scheme, str)
    return scheme, host, port, prefix


def _allow_entry(element: object, *, remote_allowed: bool) -> dict[str, object]:
    """Одна запись allowlist; отказ — `AllowlistPolicyError` со всеми slug'ами класса I."""
    scheme, host, port, prefix = _entry_parts(element)
    violations: list[str] = []
    if host not in LOOPBACK_HOSTS:
        if not remote_allowed:
            violations.append("provider_allowlist_remote_forbidden")
        if scheme == "http":
            violations.append("provider_allowlist_plaintext_remote")
    if violations:
        raise AllowlistPolicyError(violations[0], slugs=tuple(violations))
    return {"scheme": scheme, "host": host, "port": port, "path_prefix": prefix}


def parse_allow_entries(raw: object, *, remote_https_allowed: bool,
                        env_remote_enabled: bool) -> list[dict[str, object]]:
    """Нормализует `allow_base_url`; собирает все slug'и отказов (порядок, без дублей)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AllowlistPolicyError("provider_manifest_invalid")
    remote = remote_https_allowed or env_remote_enabled
    parsed: list[dict[str, object]] = []
    slugs: list[str] = []
    for item in cast("list[object]", raw):
        try:
            parsed.append(_allow_entry(item, remote_allowed=remote))
        except AllowlistPolicyError as exc:
            slugs.extend(s for s in exc.slugs if s not in slugs)
    if slugs:
        raise AllowlistPolicyError(slugs[0], slugs=tuple(slugs))
    return parsed
