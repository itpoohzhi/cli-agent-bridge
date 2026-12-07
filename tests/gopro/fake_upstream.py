"""Локальный GoPro-сервер для проверок транспорта без внешней сети."""

from __future__ import annotations

import json
import ssl
import socket
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import BaseServer
from typing import final, override

from core.gopro_limits import GoProLimits


@final
@dataclass(frozen=True, repr=False)
class CapturedRequest:
    """Запрос; автоматический repr намеренно не раскрывает Authorization."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@final
@dataclass
class Faults:
    """Управляемые неисправности; размеры и задержки задаёт вызывающий тест."""

    unauthorized_remaining: int = 0
    redirect_url: str | None = None
    redirect_status: HTTPStatus = HTTPStatus.TEMPORARY_REDIRECT
    censor: bool = False
    drip_delay_s: float = 0.0
    oversized_bytes: int = 0
    frames: tuple[bytes, ...] | None = None


def _default_frames(owner: FakeUpstream) -> tuple[bytes, ...]:
    delta: dict[str, object] = {"censor": True} if owner.faults.censor else {"content": "Ответ"}
    usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    return (
        owner.frame("delta", delta),
        owner.frame("done", {"finish_reason": "stop", "usage": usage}),
    )


class _BaseFakeHandler(BaseHTTPRequestHandler):
    """Базовый HTTP-обработчик FakeUpstream без журналирования заголовков."""

    owner: FakeUpstream

    @override
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def _reply(self, status: HTTPStatus, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        _ = self.wfile.write(body)

    def _route(self, unauthorized: bool) -> None:
        owner = self.owner
        if owner.faults.redirect_url is not None:
            self.send_response(owner.faults.redirect_status)
            self.send_header("Location", owner.faults.redirect_url)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif unauthorized:
            self._reply(HTTPStatus.UNAUTHORIZED, b'{"error":"unauthorized"}')
        elif self.path == owner.limits.token_path:
            expiry = time.time() + owner.limits.refresh_margin_s + owner.limits.safety_cap_s + owner.limits.token_timeout_s
            self._reply(HTTPStatus.OK, json.dumps({"tok": owner.token, "exp": int(expiry)}).encode())
        elif self.path == owner.limits.models_path:
            self._reply(HTTPStatus.OK, b'{"object":"list","data":[]}')
        elif self.path in (owner.limits.chat_path, owner.limits.openai_chat_path):
            self._stream()
        else:
            self._reply(HTTPStatus.NOT_FOUND, b'{"error":"not_found"}')

    def _dispatch(self) -> None:
        owner = self.owner
        length = int(self.headers.get("Content-Length", "0"))
        req = CapturedRequest(self.command, self.path, dict(self.headers.items()), self.rfile.read(length))
        with owner._lock:
            owner._requests.append(req)
            unauthorized = owner.faults.unauthorized_remaining > 0
            if unauthorized:
                owner.faults.unauthorized_remaining -= 1
        try:
            self._route(unauthorized)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _stream(self) -> None:
        owner = self.owner
        frames = owner.faults.frames if owner.faults.frames is not None else _default_frames(owner)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if owner.faults.oversized_bytes:
            self._write_oversized(owner.faults.oversized_bytes, owner.limits.read_chunk_bytes)
            return
        step = owner.limits.read_chunk_bytes
        for frame in frames:
            for offset in range(0, len(frame), step):
                if owner.faults.drip_delay_s:
                    time.sleep(owner.faults.drip_delay_s)
                _ = self.wfile.write(frame[offset : offset + step])
                self.wfile.flush()

    def _write_oversized(self, remaining: int, step: int) -> None:
        while remaining:
            size = min(remaining, step)
            _ = self.wfile.write(b"x" * size)
            self.wfile.flush()
            remaining -= size


@final
@dataclass
class FakeUpstream:
    """Потоковый HTTP/HTTPS upstream с журналом входящих запросов."""

    limits: GoProLimits
    tls_context: ssl.SSLContext | None = field(default=None, repr=False)
    faults: Faults = field(default_factory=Faults)
    token: str = field(default="fake-upstream-token", repr=False)
    _requests: list[CapturedRequest] = field(default_factory=list, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _server: ThreadingHTTPServer | None = field(default=None, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)

    @property
    def requests(self) -> tuple[CapturedRequest, ...]:
        """Возвращает согласованный снимок журнала."""
        with self._lock:
            return tuple(self._requests)

    def reset(self) -> None:
        """Сбрасывает журнал запросов и неисправности между параметрами теста."""
        with self._lock:
            self._requests.clear()
            self.faults = Faults()

    @property
    def base_url(self) -> str:
        """Адрес фактически выделенного ОС локального порта."""
        server = self._server
        if server is None:
            raise RuntimeError("fake_upstream_not_started")
        scheme = "https" if self.tls_context is not None else "http"
        return f"{scheme}://127.0.0.1:{server.server_port}"

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        @final
        class BoundHandler(_BaseFakeHandler):
            owner = self

        return BoundHandler

    def serve_connection(self, connection: socket.socket) -> None:
        """Обслуживает один настоящий HTTP-запрос без TCP bind (socketpair для CI)."""
        handler = self._handler()
        server = BaseServer(("127.0.0.1", 0), handler)
        with connection:
            _ = handler(connection, ("127.0.0.1", 0), server)

    @staticmethod
    def frame(event: str, payload: dict[str, object]) -> bytes:
        """Кодирует отдельный SSE event с обязательной пустой строкой."""
        return (
            f"event: {event}\ndata: "
            + json.dumps(payload, ensure_ascii=False)
            + "\n\n"
        ).encode("utf-8")

    def __enter__(self) -> FakeUpstream:
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        server.daemon_threads = True
        if self.tls_context is not None:
            server.socket = self.tls_context.wrap_socket(
                server.socket, server_side=True
            )
        self._server = server
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": self.limits.token_backoff_base_s},
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        server, thread = self._server, self._thread
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=self.limits.token_timeout_s)
            if thread.is_alive():
                raise RuntimeError("fake_upstream_shutdown_failed")
        self._server = None
        self._thread = None
