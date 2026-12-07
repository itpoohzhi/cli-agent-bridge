"""Single-flight менеджер Bearer-токенов GoPro (AD-006, Gate 15/16).

Таймауты, повторы, backoff и cooldown берутся только из GoProLimits (SSOT).
Сеть: строгий TLS, без прокси и редиректов, белый список шести заголовков.
"""

from __future__ import annotations

import json
import math
import os
import random
import socket
import ssl
import threading
import time
from collections.abc import Mapping
from http.client import HTTPSConnection, HTTPResponse
from pathlib import Path
from typing import cast, final, override
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPRedirectHandler, HTTPSHandler, OpenerDirector, ProxyHandler, Request,
    build_opener,
)

from core.gopro_credentials import GoProCredentials, redact_auth_text
from core.gopro_limits import GoProLimits

__all__ = ["GigaChatTokenManager", "GoProTokenError", "NoRedirectHandler", "resolve_ca_file"]

_OUTBOUND_HEADERS = frozenset(
    "authorization content-type accept x-session-id x-request-id user-agent".split()
)
_HTTP_UNAUTHORIZED = 401  # коды протокола HTTP, не эксплуатационные пороги
_HTTP_FORBIDDEN = 403
_HALF_DIVISOR = 2  # математическая половина: кламп TTL и equal-jitter backoff


@final
class GoProTokenError(RuntimeError):
    """Отказ токена: slug безопасен, retryable разрешает ограниченные повторы."""

    def __init__(self, slug: str, *, retryable: bool = False) -> None:
        super().__init__(slug)
        self.slug: str = slug
        self.retryable: bool = retryable


@final
class NoRedirectHandler(HTTPRedirectHandler):
    """Любой HTTP 3xx — отказ: Basic/Bearer не уходят на другой origin."""

    @override
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        code = args[2] if len(args) > 2 else kwargs.get("code", "")
        raise GoProTokenError(f"gopro_redirect_forbidden_{code}")


def resolve_ca_file(ca_file: str | None, limits: GoProLimits) -> str | None:
    """Выбирает CA-бандл: явный путь, env SSOT, SSL_CERT_FILE или fallback из SSOT."""
    for candidate in (ca_file, os.environ.get(limits.ca_file_env), os.environ.get("SSL_CERT_FILE")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    for path in limits.ca_file_fallbacks:
        if Path(path).is_file():
            return path
    return None


class _SplitTimeoutHTTPSConnection(HTTPSConnection):
    """Connect использует исходный timeout; заголовки — отдельный per-read timeout."""

    _headers_timeout_s: float | None = None

    @override
    def getresponse(self) -> HTTPResponse:
        timeout = self._headers_timeout_s
        sock = cast("object", self.sock)
        if timeout is not None and isinstance(sock, socket.socket):
            previous = sock.gettimeout()
            sock.settimeout(timeout)
            try:
                return super().getresponse()
            finally:
                if cast("object", self.sock) is sock and sock.fileno() != -1:
                    try:
                        sock.settimeout(previous)
                    except OSError:
                        pass
        return super().getresponse()


@final
class _SplitTimeoutHTTPSHandler(HTTPSHandler):
    """Сохраняет стандартный urllib opener и его механизм открытия соединения."""

    def __init__(self, context: ssl.SSLContext, headers_timeout_s: float) -> None:
        super().__init__(context=context)
        self._tls_context: ssl.SSLContext = context

        @final
        class _Bound(_SplitTimeoutHTTPSConnection):
            _headers_timeout_s: float | None = headers_timeout_s

        self._connection_cls: type[HTTPSConnection] = _Bound

    @override
    def https_open(self, req: Request) -> HTTPResponse:
        if cast("object", getattr(req, "_tunnel_host", None)):
            raise URLError("Tunnel connection not supported")
        return self.do_open(self._connection_cls, req, context=self._tls_context)


def build_secure_opener(
    ca_file: str | None = None, *, headers_timeout_s: float | None = None,
) -> OpenerDirector:
    """Строгий TLS, без прокси/редиректов; отдельный timeout заголовков опционален."""
    raw_timeout: object = cast('object', headers_timeout_s)
    timeout_val: float | None = None
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ValueError("gopro_headers_timeout_invalid")
        timeout_val = float(raw_timeout)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ValueError("gopro_headers_timeout_invalid")
    context = ssl.create_default_context(cafile=ca_file or None)
    handler = (
        HTTPSHandler(context=context) if timeout_val is None
        else _SplitTimeoutHTTPSHandler(context, timeout_val)
    )
    return build_opener(ProxyHandler({}), handler, NoRedirectHandler())


def filter_outbound_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Оставляет только шесть разрешённых исходящих заголовков запроса."""
    return {n: v for n, v in headers.items() if n.lower() in _OUTBOUND_HEADERS}


@final
class GigaChatTokenManager:
    """Один активный запрос токена на процесс; остальные ждут на Condition."""

    def __init__(
        self, credentials: GoProCredentials, limits: GoProLimits,
        *, ca_file: str | None = None,
    ) -> None:
        self._credentials: GoProCredentials = credentials
        self._limits: GoProLimits = limits
        self._condition: threading.Condition = threading.Condition()
        self._token: str = ""
        self._deadline: float = float()
        self._cooldown_until: float = float()
        self._refreshing: bool = False
        ca = resolve_ca_file(ca_file, limits)
        self._opener: OpenerDirector = build_secure_opener(ca)

    def _acquire_cached_or_slot(self) -> str | None:
        """Возвращает живой токен или захватывает слот single-flight обновления."""
        with self._condition:
            wait_until = time.monotonic() + self._limits.token_timeout_s
            while True:
                now = time.monotonic()
                if self._token and now < self._deadline:
                    return self._token
                if now < self._cooldown_until:
                    raise GoProTokenError("gopro_token_cooldown")
                if not self._refreshing:
                    self._refreshing = True
                    return None
                remaining = wait_until - now
                if remaining <= float():
                    raise GoProTokenError("gopro_token_wait_timeout", retryable=True)
                _ = self._condition.wait(remaining)

    def get_token(self) -> str:
        """Живой токен с упреждающим обновлением на refresh_margin_s до exp."""
        cached = self._acquire_cached_or_slot()
        if cached is not None:
            return cached
        try:
            token, deadline = self._fetch()
        except GoProTokenError:
            with self._condition:
                self._refreshing = False
                self._cooldown_until = time.monotonic() + self._limits.token_cooldown_s
                self._condition.notify_all()
            raise
        with self._condition:
            self._token, self._deadline = token, deadline
            self._cooldown_until = float()
            self._refreshing = False
            self._condition.notify_all()
        return token

    def invalidate_if_matches(self, failed_token: str) -> bool:
        """Сброс только при точном совпадении: один refresh на серию 401."""
        with self._condition:
            if not failed_token or failed_token != self._token:
                return False
            self._token = ""
            self._deadline = float()
            self._condition.notify_all()
            return True

    def invalidate(self, failed_token: str) -> bool:
        """Псевдоним compare-and-invalidate для вызывающей стороны."""
        return self.invalidate_if_matches(failed_token)

    def _fetch(self) -> tuple[str, float]:
        """Ограниченные повторы с экспоненциальным equal-jitter backoff."""
        delay = self._limits.token_backoff_base_s
        attempt = int()
        while True:
            try:
                return self._fetch_once()
            except GoProTokenError as error:
                attempt += 1
                if not error.retryable or attempt >= self._limits.token_retry_count:
                    raise
                half = delay / _HALF_DIVISOR
                time.sleep(half + half * random.random())
                delay = min(self._limits.token_backoff_cap_s, delay + delay)

    def _fetch_once(self) -> tuple[str, float]:
        """Один POST /v1/token с Basic-авторизацией и белым списком заголовков."""
        headers = filter_outbound_headers(
            {
                "Authorization": self._credentials.basic_authorization(),
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self._limits.user_agent,
            }
        )
        url = self._credentials.base_url + self._limits.token_path
        request = Request(url, data=b"", headers=headers, method="POST")
        timeout = self._limits.token_timeout_s
        try:
            response = cast("HTTPResponse", self._opener.open(request, timeout=timeout))
        except HTTPError as error:
            code = error.code
            error.close()
            fatal = code in (_HTTP_UNAUTHORIZED, _HTTP_FORBIDDEN)
            raise GoProTokenError(f"gopro_token_http_{code}", retryable=not fatal) from None
        except (URLError, OSError, ValueError) as error:
            detail = redact_auth_text(str(error), self._credentials.secrets())
            raise GoProTokenError(f"gopro_transport:{detail}", retryable=True) from None
        try:
            raw = response.read(self._limits.max_response_bytes)
        finally:
            response.close()
        return self._parse(raw)

    def _parse(self, raw: bytes) -> tuple[str, float]:
        """exp (Unix epoch) -> монотонный дедлайн с клампом запаса обновления."""
        try:
            payload = cast("object", json.loads(raw))
        except ValueError:
            raise GoProTokenError("gopro_token_bad_json", retryable=True) from None
        if not isinstance(payload, Mapping):
            raise GoProTokenError("gopro_token_bad_payload", retryable=True)
        data = cast("Mapping[str, object]", payload)
        token, exp = data.get("tok"), data.get("exp")
        if not isinstance(token, str) or not token.strip():
            raise GoProTokenError("gopro_token_missing_tok")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise GoProTokenError("gopro_token_missing_exp")
        ttl = float(exp) - time.time()
        margin = self._limits.refresh_margin_s
        if ttl <= margin:
            margin = min(margin, ttl / _HALF_DIVISOR)
        if ttl - margin <= float():
            raise GoProTokenError("gopro_token_ttl_too_short")
        return token, time.monotonic() + ttl - margin
