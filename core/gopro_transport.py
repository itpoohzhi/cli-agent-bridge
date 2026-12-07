"""Защищённый HTTPS-транспорт GoPro с ограниченной конкурентностью.

Учётные данные остаются в памяти. Любая отправка заново проверяет origin;
редиректы, прокси и произвольные клиентские заголовки запрещены.
"""

from __future__ import annotations

import errno
import logging
import socket
import threading
import time
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from http.client import HTTPResponse
from typing import NotRequired, TypedDict, Unpack, cast, final
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import OpenerDirector, Request

from core.gopro_credentials import GoProCredentials
from core.gopro_error_detail import extract_upstream_error_detail
from core.gopro_errors import (
    GoProUpstreamError, map_transport_failure, map_upstream_status,
    presend_concurrency_error, presend_transport_error,
    request_body_too_large, response_body_too_large,
    upstream_invalid_response,
)
from core.gopro_limits import GoProLimits
from core.gopro_sse import iter_gopro_chunks
from core.gopro_token_manager import (
    GigaChatTokenManager, GoProTokenError, build_secure_opener,
    filter_outbound_headers, resolve_ca_file,
)
from core.url_origin_policy import remote_https_origin_valid

_LOG = logging.getLogger(__name__)
_HTTPS_PORT = 443  # Стандартный порт протокола HTTPS.


def _log_open_failure(error: URLError | OSError) -> None:
    reason = error.reason if isinstance(error, URLError) else None
    reason_type = type(reason).__name__ if reason is not None else "none"
    target = reason if isinstance(reason, BaseException) else error
    err_no = cast("object", getattr(target, "errno", None))
    clean_errno = err_no if isinstance(err_no, int) and not isinstance(err_no, bool) else None
    is_timeout = (
        isinstance(error, TimeoutError) or isinstance(reason, TimeoutError)
        or clean_errno == errno.ETIMEDOUT
    )
    _LOG.warning(
        "gopro_open_failed err_type=%s reason_type=%s errno=%s is_timeout=%s",
        type(error).__name__, reason_type, clean_errno, is_timeout,
    )


def build_outbound_headers(
    authorization: str,
    limits: GoProLimits,
    *,
    request_id: str = "",
    session_id: str = "",
    accept: str = "text/event-stream",
) -> dict[str, str]:
    """Строит заголовки только из доверенных значений, без клиентского auth."""
    headers = {
        "Authorization": authorization,
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": limits.user_agent,
    }
    if request_id:
        headers["X-Request-ID"] = request_id
    if session_id:
        headers["X-Session-ID"] = session_id
    for value in headers.values():
        if "\r" in value or "\n" in value:
            raise ValueError("gopro_header_invalid")
    return filter_outbound_headers(headers)


class TransportOptions(TypedDict):
    """Обязательные и необязательные параметры HTTPS-транспорта GoPro."""

    max_concurrent: int
    idle_timeout_s: float
    ca_file: NotRequired[str | None]
    slots: NotRequired[threading.Semaphore | None]
    token_manager: NotRequired[GigaChatTokenManager | None]


@final
class GoProTransport:
    """Один транспорт адаптера; слот удерживается до закрытия ответа."""

    def __init__(
        self,
        credentials: GoProCredentials,
        limits: GoProLimits,
        allow_base_url: Sequence[Mapping[str, object]],
        **options: Unpack[TransportOptions],
    ) -> None:
        max_concurrent = options["max_concurrent"]
        idle_timeout_s = options["idle_timeout_s"]
        ca_file = resolve_ca_file(options.get("ca_file"), limits)
        token_manager = options.get("token_manager")
        if not int() < max_concurrent <= limits.max_concurrent_max:
            raise ValueError("gopro_max_concurrent_invalid")
        if not float() < idle_timeout_s <= limits.safety_cap_s:
            raise ValueError("gopro_idle_timeout_invalid")
        self._credentials: GoProCredentials = credentials
        self._limits: GoProLimits = limits
        self._allow: tuple[Mapping[str, object], ...] = tuple(dict(e) for e in allow_base_url)
        self._idle_timeout_s: float = idle_timeout_s
        self._slots: threading.Semaphore = options.get("slots") or threading.Semaphore(max_concurrent)
        self._lock: threading.Lock = threading.Lock()
        self._active: int = int()
        self.validate_endpoint()
        self._token_manager: GigaChatTokenManager = (
            token_manager or GigaChatTokenManager(credentials, limits, ca_file=ca_file)
        )
        self._opener: OpenerDirector = build_secure_opener(
            ca_file, headers_timeout_s=self._idle_timeout_s,
        )

    def validate_endpoint(self) -> None:
        """Проверяет точный origin до получения токена и перед отправкой."""
        url = self._credentials.base_url
        if not remote_https_origin_valid(url):
            raise ValueError("gopro_origin_denied")
        parts = urlsplit(url)
        port = parts.port if parts.port is not None else _HTTPS_PORT
        if parts.path.strip("/") or not any(
            entry.get("scheme") == parts.scheme
            and entry.get("host") == parts.hostname
            and entry.get("port", _HTTPS_PORT) == port
            and entry.get("path_prefix", "/") in ("", "/")
            for entry in self._allow
        ):
            raise ValueError("gopro_origin_denied")

    def active_count(self) -> int:
        """Снимок числа занятых слотов."""
        with self._lock:
            return self._active

    def _get_token_or_presend(self) -> str:
        try:
            return self._token_manager.get_token()
        except GoProTokenError:
            raise presend_transport_error("gopro_token_unavailable") from None

    def _raise_http(self, error: HTTPError) -> None:
        status = error.code
        try:
            raw = error.read(self._limits.read_chunk_bytes)
        except OSError:
            raw = b""
        finally:
            error.close()
        secrets = self._credentials.secrets()
        detail = extract_upstream_error_detail(raw, extra_secrets=secrets)
        _LOG.warning(
            "gopro_upstream_http_error status=%d detail=%s", status, detail or "-"
        )
        raise GoProUpstreamError(
            map_upstream_status(
                status,
                detail=detail,
                retry_after_s=self._limits.retry_after_s,
                extra_secrets=secrets,
            )
        ) from None

    def _open_with_refresh(
        self, path: str, body: bytes, request_id: str, session_id: str
    ) -> HTTPResponse:
        token = self._get_token_or_presend()
        try:
            return self._open_once(path, body, token, request_id, session_id)
        except HTTPError as error:
            if error.code != HTTPStatus.UNAUTHORIZED:
                self._raise_http(error)
            error.close()
        _ = self._token_manager.invalidate_if_matches(token)
        token = self._get_token_or_presend()
        try:
            return self._open_once(path, body, token, request_id, session_id)
        except HTTPError as retry_error:
            self._raise_http(retry_error)
            raise  # unreachable

    def _precheck_open(self, path: str, body: bytes) -> None:
        if path not in (self._limits.chat_path, self._limits.openai_chat_path, self._limits.models_path):
            raise ValueError("gopro_path_denied")
        if len(body) > self._limits.max_body_bytes:
            raise GoProUpstreamError(request_body_too_large(len(body), self._limits.max_body_bytes))
        if not self._slots.acquire(blocking=False):
            raise presend_concurrency_error()

    @contextmanager
    def open(
        self, path: str, body: bytes, *, request_id: str = "", session_id: str = "",
    ) -> Generator[HTTPResponse, None, None]:
        """Открывает models/chat; один 401 допускает compare-and-refresh."""
        self._precheck_open(path, body)
        response: HTTPResponse | None = None
        with self._lock:
            self._active += 1
        try:
            self.validate_endpoint()
            response = self._open_with_refresh(path, body, request_id, session_id)
            if response.status != HTTPStatus.OK:
                raise GoProUpstreamError(map_upstream_status(response.status))
            echo = response.getheader("X-Request-ID")
            if echo is not None and request_id and echo != request_id:
                _LOG.warning("gopro_request_id_echo_mismatch")
            yield response
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                with self._lock:
                    self._active -= 1
                self._slots.release()

    def _open_once(
        self, path: str, body: bytes, token: str,
        request_id: str, session_id: str,
    ) -> HTTPResponse:
        """Не раскрывает сетевые/auth-диагностики вызывающей стороне."""
        self.validate_endpoint()
        models = path == self._limits.models_path
        headers = build_outbound_headers(
            "Bearer " + token, self._limits,
            request_id=request_id, session_id=session_id,
            accept="application/json" if models else "text/event-stream",
        )
        request = Request(
            self._credentials.base_url + path,
            data=None if models else body,
            headers=headers,
            method="GET" if models else "POST",
        )
        try:
            return cast(
                "HTTPResponse",
                self._opener.open(
                    request, timeout=self._limits.connect_timeout_s
                ),
            )
        except HTTPError:
            raise
        except GoProTokenError:
            raise GoProUpstreamError(
                upstream_invalid_response("gopro_redirect_forbidden")
            ) from None
        except (URLError, OSError) as error:
            _log_open_failure(error)
            raise presend_transport_error("gopro_connect_failed") from None

    def chunks(self, response: HTTPResponse) -> Iterator[bytes]:
        """Читает TLS-чанки со скользящим idle и внешним safety cap."""
        observed = int()
        started = time.monotonic()

        def read_chunk(size: int, timeout: float) -> bytes:
            fp = cast("object", response.fp)
            raw = cast("object", getattr(fp, "raw", None))
            sock = cast("object", getattr(raw, "_sock", None))
            if not isinstance(sock, socket.socket):
                raise OSError("gopro_socket_unavailable")
            sock.settimeout(timeout)
            piece = response.read1(size)
            if time.monotonic() - started >= self._limits.safety_cap_s:
                raise TimeoutError("gopro_safety_cap_exceeded")
            return piece

        try:
            for piece in iter_gopro_chunks(
                read_chunk, self._limits, idle_timeout_s=self._idle_timeout_s
            ):
                observed += len(piece)
                if observed > self._limits.max_response_bytes:
                    raise GoProUpstreamError(
                        response_body_too_large(
                            observed, self._limits.max_response_bytes
                        )
                    )
                yield piece
        except OSError:
            raise GoProUpstreamError(
                map_transport_failure(OSError("gopro_read_failed"))
            ) from None
