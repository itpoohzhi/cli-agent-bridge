"""Политика заголовков ответа: loopback-гейт, allowlist адаптера, авторитетные заголовки движка.

Чистый, не выполняющий сетевых/дисковых операций модуль. Партия
адаптерских заголовков принимается строго целиком или отбрасывается
целиком — без частичной записи и без логирования значений заголовков.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.adapter_hooks import ResponseHeaders
from core.engine_profile import EngineProfile

__all__ = (
    "MAX_ADAPTER_HEADERS",
    "MAX_ADAPTER_HEADER_BYTES",
    "RESERVED_ENGINE_PREFIX",
    "FORBIDDEN_HEADER_NAMES",
    "is_loopback_peer",
    "HeaderFilterResult",
    "filter_adapter_headers",
    "build_authoritative_headers",
)

MAX_ADAPTER_HEADERS: Final[int] = 16
MAX_ADAPTER_HEADER_BYTES: Final[int] = 8192
RESERVED_ENGINE_PREFIX: Final[str] = "x-bridge-"

FORBIDDEN_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        # framing
        "content-length", "transfer-encoding", "host", "te", "trailers",
        # hop-by-hop
        "connection", "keep-alive", "upgrade", "proxy-authenticate", "proxy-authorization",
        # auth/cookie
        "authorization", "cookie", "set-cookie",
        # CORS
        "access-control-allow-origin", "access-control-allow-credentials",
        "access-control-allow-headers", "access-control-allow-methods",
        "access-control-expose-headers", "vary",
        # авторитетные/транспортные
        "server", "date", "location", "retry-after", "content-type", "cache-control",
    }
)

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _strip_peer_host(peer_host: str) -> str:
    """Снимает `[...]`-обрамление и `%zone` у литерала IP пира."""
    candidate = peer_host.strip()
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    return candidate


def is_loopback_peer(peer_host: str | None) -> bool:
    """Определяет loopback строго по IP пира сокета (не по заголовкам прокси)."""
    if not peer_host:
        return False
    try:
        addr = ipaddress.ip_address(_strip_peer_host(peer_host))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped
        if mapped is not None:
            return mapped.is_loopback
    return addr.is_loopback


@dataclass(frozen=True, slots=True)
class HeaderFilterResult:
    """Результат атомарного фильтра партии заголовков адаптера."""

    headers: tuple[tuple[str, str], ...] = ()
    dropped_batch: bool = False
    drop_reason: str = ""
    rejected_count: int = 0


def _reject(reason: str, rejected_count: int) -> HeaderFilterResult:
    return HeaderFilterResult(dropped_batch=True, drop_reason=reason, rejected_count=rejected_count)


def _to_pairs(headers: ResponseHeaders | Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    if isinstance(headers, ResponseHeaders):
        return headers.as_pairs()
    return tuple(headers)


def _size_violation(pairs: tuple[tuple[str, str], ...]) -> str:
    if len(pairs) > MAX_ADAPTER_HEADERS:
        return "header_count_exceeded"
    total = sum(len(k.encode("utf-8")) + len(v.encode("utf-8")) + 4 for k, v in pairs)
    if total > MAX_ADAPTER_HEADER_BYTES:
        return "header_bytes_exceeded"
    return ""


def _has_bad_chars(text: str, *, latin1_only: bool) -> bool:
    for ch in text:
        code = ord(ch)
        if ch in ("\r", "\n", "\x00"):
            return True
        if code < 0x20 and ch != "\t":
            return True
        if code == 0x7F:
            return True
        if latin1_only and code > 0xFF:
            return True
    return False


def _validate_pair(name: str, value: str, seen: set[str], profile: EngineProfile) -> str:
    """Проверяет одну пару заголовка; возвращает код причины отказа либо пустую строку."""
    if not _TOKEN_RE.match(name):
        return "invalid_header_name"
    if _has_bad_chars(name, latin1_only=False) or _has_bad_chars(value, latin1_only=True):
        return "invalid_header_value"
    lower = name.lower()
    if lower in seen:
        return "duplicate_header_name"
    seen.add(lower)
    if lower.startswith(RESERVED_ENGINE_PREFIX) or lower in FORBIDDEN_HEADER_NAMES:
        return "forbidden_header_name"
    if lower not in profile.adapter_header_allowlist:
        return "not_in_allowlist"
    return ""


def filter_adapter_headers(
    profile: EngineProfile,
    peer_host: str | None,
    headers: ResponseHeaders | Sequence[tuple[str, str]],
) -> HeaderFilterResult:
    """Атомарный барьер: партия адаптерских заголовков принимается целиком либо отбрасывается целиком."""
    pairs = _to_pairs(headers)
    if not pairs:
        return HeaderFilterResult()
    if not is_loopback_peer(peer_host):
        return _reject("non_loopback_peer", len(pairs))
    size_reason = _size_violation(pairs)
    if size_reason:
        return _reject(size_reason, len(pairs))
    seen: set[str] = set()
    for name, value in pairs:
        reason = _validate_pair(name, value, seen, profile)
        if reason:
            return _reject(reason, len(pairs))
    return HeaderFilterResult(headers=pairs)


def _clean_header_value(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").replace("\x00", "")


def build_authoritative_headers(
    git_head_sha: str,
    boot_ts: str,
    *,
    draining: bool = False,
    retry_after_s: int | None = None,
    include_build_headers: bool = True,
) -> tuple[tuple[str, str], ...]:
    """Чистый детерминированный конструктор авторитетных заголовков движка."""
    result: list[tuple[str, str]] = []
    if include_build_headers and not draining:
        clean_sha = _clean_header_value(git_head_sha)
        if clean_sha:
            result.append(("X-Bridge-Git-Head-Sha", clean_sha))
        clean_boot_ts = _clean_header_value(boot_ts)
        if clean_boot_ts:
            result.append(("X-Bridge-Boot-Ts", clean_boot_ts))
    if draining:
        result.append(("X-Bridge-Draining", "true"))
    if retry_after_s is not None and retry_after_s > 0:
        result.append(("Retry-After", str(int(retry_after_s))))
    return tuple(result)
