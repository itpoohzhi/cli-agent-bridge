"""Общий HTTP-runtime профилей движка без зависимости от транспортов адаптеров."""
from __future__ import annotations
import importlib
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar, cast
from core.adapter_hooks import DrainStatus, ResponseHeaders
from core.backend_adapter import AdapterRegistry, BackendAdapter
from core.engine_profile import (EngineProfile, HubProfile, SingleAdapterProfile, build_hub_profile,
                                 build_single_adapter_profile, resolve_expected_tokens, verify_client_token)
from core.response_header_policy import build_authoritative_headers, filter_adapter_headers
from core.zen_reload_route import RELOAD_PATHS, load_in_process_zen_adapter, resolve_reload_handler, single_adapter_server_version
__all__ = ("DEFAULT_MAX_INFLIGHT_BODY_BYTES", "DEFAULT_MAX_BODY_BYTES", "BridgeByteBudget",
           "format_sse_data", "format_sse_done", "format_sse_comment", "extract_bearer_token",
           "EngineHTTPServer", "EngineRuntime")
DEFAULT_MAX_INFLIGHT_BODY_BYTES = 536_870_912
DEFAULT_MAX_BODY_BYTES = 67_108_864
class BridgeByteBudget:
    """Потокобезопасный байтовый бюджет допуска."""
    def __init__(self, total: int):
        self.total: int = int(total)
        self._used: int = 0
        self._lock: threading.Lock = threading.Lock()
    def reserve(self, amount: int) -> bool:
        with self._lock:
            if amount < 0 or self._used + amount > self.total:
                return False
            self._used += amount
            return True
    def release(self, amount: int) -> None:
        with self._lock:
            self._used = max(0, self._used - max(0, int(amount)))
    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used
def format_sse_data(payload: Mapping[str, object]) -> bytes:
    return ("data: " + json.dumps(dict(payload), ensure_ascii=False) + "\n\n").encode("utf-8")
def format_sse_done() -> bytes:
    return b"data: [DONE]\n\n"
def format_sse_comment(text: str = "keepalive") -> bytes:
    return (": " + text.replace("\r", "").replace("\n", "\n: ") + "\n\n").encode("utf-8")
def extract_bearer_token(headers: Mapping[str, str]) -> str | None:
    values = {key.lower(): value for key, value in headers.items()}
    parts = values.get("authorization", "").split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return values.get("x-api-key", "").strip() or None
@dataclass
class EngineRuntime:
    """Общий владелец профиля, авторизации, бюджетов и заголовков."""
    profile: EngineProfile
    registry: AdapterRegistry
    git_head_sha: str
    boot_ts: str
    byte_budget: BridgeByteBudget
    env: Mapping[str, str]
    agy_factory: Callable[[], BackendAdapter] | None = None
    zen_factory: Callable[[], BackendAdapter] | None = None
    agy_adapter: BackendAdapter | None = field(default=None, init=False)
    zen_adapter: BackendAdapter | None = field(default=None, init=False)
    security_dropped_headers: int = field(default=0, init=False)
    _security_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _draining: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    @classmethod
    def for_hub(cls, registry: AdapterRegistry, build_info: object, *, env: Mapping[str, str] | None = None,
                max_inflight_bytes: int = DEFAULT_MAX_INFLIGHT_BODY_BYTES,
                agy_factory: Callable[[], BackendAdapter] | None = None,
                zen_factory: Callable[[], BackendAdapter] | None = None) -> EngineRuntime:
        source = os.environ if env is None else env
        boot: object = getattr(build_info, "boot_ts", "")
        stamp = f"{boot:.3f}" if isinstance(boot, (int, float)) else str(boot)
        return cls(build_hub_profile(source), registry, str(getattr(build_info, "git_head_sha", "")),
                   stamp, BridgeByteBudget(max_inflight_bytes), source, agy_factory, zen_factory)
    @classmethod
    def for_single_adapter(cls, adapter: BackendAdapter, *, git_head_sha: str = "", boot_ts: str = "",
                           env: Mapping[str, str] | None = None,
                           max_inflight_bytes: int = DEFAULT_MAX_INFLIGHT_BODY_BYTES,
                           adapter_kind: str = "agy") -> EngineRuntime:
        profile = build_single_adapter_profile(adapter_kind)
        registry = AdapterRegistry()
        registry.register(adapter)
        return cls(profile, registry, git_head_sha, boot_ts, BridgeByteBudget(max_inflight_bytes),
                   os.environ if env is None else env)
    def resolve_in_process_agy_adapter(self) -> BackendAdapter | None:
        if not isinstance(self.profile, HubProfile) or not self.profile.agy_in_process_enabled:
            return None
        if self.agy_factory is not None:
            return self.agy_factory()
        return cast(Callable[[], BackendAdapter], getattr(importlib.import_module("adapters.agy_adapter"), "AgyAdapter"))()
    def start(self) -> None:
        if isinstance(self.profile, HubProfile) and self.profile.agy_in_process_enabled and self.agy_adapter is None:
            adapter = self.resolve_in_process_agy_adapter()
            if adapter is not None:
                try:
                    result = adapter.startup()
                    if not result.ok:
                        raise RuntimeError(result.reason)
                    self.registry.register(adapter)
                except Exception:
                    adapter.shutdown()
                    raise
                self.agy_adapter = adapter
        if isinstance(self.profile, HubProfile) and self.profile.zen_in_process_enabled and self.zen_adapter is None:
            adapter = load_in_process_zen_adapter(self.zen_factory)
            try:
                result = adapter.startup()
                if not result.ok:
                    raise RuntimeError(result.reason)
                self.registry.register(adapter)
            except Exception:
                adapter.shutdown()
                raise
            self.zen_adapter = adapter
    def close(self) -> None:
        try:
            _ = self.begin_drain_all()
        finally:
            self.registry.shutdown()
    def authorize(self, headers: Mapping[str, str]) -> bool:
        expected = resolve_expected_tokens(self.profile, self.env)
        return verify_client_token(self.profile, extract_bearer_token(headers), expected)
    def health_headers(self, *, draining: bool, include_build_headers: bool = True) -> dict[str, str]:
        # Исторический health хаба сохраняет провенанс и при остановке.
        headers = dict(build_authoritative_headers(self.git_head_sha, self.boot_ts, draining=draining,
                                                   include_build_headers=include_build_headers))
        if draining and include_build_headers and isinstance(self.profile, HubProfile):
            headers.update(build_authoritative_headers(self.git_head_sha, self.boot_ts))
        return headers
    def collect_response_headers(self, *, peer_host: str | None, draining: bool,
                                 adapter_headers: ResponseHeaders | Sequence[tuple[str, str]] = (),
                                 retry_after_s: int | None = None,
                                 include_build_headers: bool = True) -> tuple[tuple[str, str], ...]:
        filtered = filter_adapter_headers(self.profile, peer_host, adapter_headers)
        if filtered.dropped_batch:
            with self._security_lock:
                self.security_dropped_headers = min(sys.maxsize, self.security_dropped_headers + 1)
        return build_authoritative_headers(self.git_head_sha, self.boot_ts, draining=draining,
                   retry_after_s=retry_after_s, include_build_headers=include_build_headers) + filtered.headers
    @property
    def is_draining(self) -> bool:
        return self._draining.is_set()
    @property
    def retry_after_s(self) -> int:
        try:
            return max(1, int(self.env.get("BRIDGE_RETRY_AFTER_S", "5")))
        except ValueError:
            return 5
    def begin_drain_all(self) -> tuple[DrainStatus, ...]:
        self._draining.set()
        statuses: list[DrainStatus] = []
        for adapter in self.registry.adapters():
            try: statuses.append(adapter.begin_drain())  # noqa: E701
            except Exception: statuses.append(DrainStatus(draining=True, reason="begin_drain_failed"))  # noqa: E701
        return tuple(statuses)
    def build_single_adapter_handler(self, *, drain_payload_fn: Callable[[bool], dict[str, object]],
            is_draining_fn: Callable[[], bool], health_payload_fn: Callable[[bool], dict[str, object]],
            models_payload_fn: Callable[[], dict[str, object]],
            chat_handler_fn: Callable[[BaseHTTPRequestHandler, dict[str, object]], None]) -> type[BaseHTTPRequestHandler]:
        if not isinstance(self.profile, SingleAdapterProfile):
            raise ValueError("single_adapter_profile_required")
        kind, reload = self.profile.adapter_kind, next(filter(None, map(resolve_reload_handler, self.registry.adapters())), None)
        class Handler(_SingleAdapterHandler):
            runtime: ClassVar[EngineRuntime] = self
            routes: ClassVar[_Routes] = _Routes(drain_payload_fn, is_draining_fn, health_payload_fn, models_payload_fn, chat_handler_fn, reload)
            server_version: str = single_adapter_server_version(kind)
        return Handler
class EngineHTTPServer(ThreadingHTTPServer):
    """HTTP-сервер с ограничением соединений и отдельным закрытием listener."""
    allow_reuse_address: bool = True
    daemon_threads: bool = False
    request_queue_size: int = 64
    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type[BaseHTTPRequestHandler], *,
                 runtime: EngineRuntime, max_connections: int = 128,
                 on_listener_close: Callable[[], None] | None = None):
        self.runtime: EngineRuntime = runtime
        self._limit: int = max_connections
        self._gate: threading.BoundedSemaphore = threading.BoundedSemaphore(max_connections)
        self._lock: threading.Lock = threading.Lock()
        self._listener_closed: bool = False
        self._on_listener_close: Callable[[], None] | None = on_listener_close
        self.overloaded_rejects: int = 0
        self._connections: dict[socket.socket, tuple[bool, float]] = {}
        super().__init__(server_address, RequestHandlerClass)
    def graceful_close_listener(self) -> None:
        with self._lock:
            if self._listener_closed:
                return
            self.socket.close()
            self._listener_closed = True
        if self._on_listener_close is not None:
            self._on_listener_close()
    def process_request(self, request: object, client_address: tuple[str, int]) -> None:
        assert isinstance(request, socket.socket)
        if not self._gate.acquire(blocking=False):
            with self._lock:
                self.overloaded_rejects += 1
            headers = self.runtime.collect_response_headers(peer_host=client_address[0], retry_after_s=self.runtime.retry_after_s,
                                                            draining=self._listener_closed or self.runtime.is_draining)
            wire = "HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n"
            try:
                request.sendall((wire + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n").encode("latin-1"))
            finally:
                self.shutdown_request(request)
            return
        with self._lock:
            self._connections[request] = (True, time.monotonic())
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release_connection(request)
            raise
    def process_request_thread(self, request: object, client_address: tuple[str, int]) -> None:
        assert isinstance(request, socket.socket)
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_connection(request)
    def _release_connection(self, request: socket.socket) -> None:
        with self._lock:
            _ = self._connections.pop(request, None)
        self._gate.release()
    def set_connection_active(self, request: socket.socket, active: bool) -> bool:
        with self._lock:
            if request not in self._connections:
                return False
            self._connections[request] = (active, time.monotonic())
            return True
    def admission_snapshot(self) -> dict[str, int | float]:
        with self._lock:
            idle = [stamp for active, stamp in self._connections.values() if not active]
            return dict(active=len(self._connections) - len(idle), idle=len(idle), total=len(self._connections),
                        limit=self._limit, max_idle_age_s=time.monotonic() - min(idle) if idle else 0.0,
                        overloaded_rejects=self.overloaded_rejects)
@dataclass(frozen=True)
class _Routes:
    drain: Callable[[bool], dict[str, object]]
    draining: Callable[[], bool]
    health: Callable[[bool], dict[str, object]]
    models: Callable[[], dict[str, object]]
    chat: Callable[[BaseHTTPRequestHandler, dict[str, object]], None]
    reload: Callable[[], dict[str, object]] | None = None
class _SingleAdapterHandler(BaseHTTPRequestHandler):
    """Маршрутизация одиночного адаптера с общими барьерами движка."""
    runtime: ClassVar[EngineRuntime]
    routes: ClassVar[_Routes]
    close_connection: bool
    server_version = "agy-bridge/1.0"
    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        draining, path = self.routes.draining(), self.path.split("?", 1)[0]
        health, chat = path in ("/health", "/v1/health"), path in ("/v1/chat/completions", "/chat/completions")
        wire = (health and draining) or (chat and status == 503)  # эталон :9887: draining-ответы без charset
        build = health and not draining
        self.send_response(status)
        self.send_header("Content-Type", "application/json" if wire else "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in self.runtime.collect_response_headers(peer_host=self.client_address[0], draining=wire,
                retry_after_s=self.runtime.retry_after_s if chat and status == 503 else None, include_build_headers=build):
            self.send_header(key, value)
        self.end_headers()
        _ = self.wfile.write(body)
    def _error(self, status: int) -> None:
        self.close_connection = True
        self._send_json(status, {"error": {"code": status, "message": self.responses[status][0]}})
    def _dispatch(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        if method == "GET" and path in ("/health", "/v1/health"):
            return self._send_json(200, self.routes.health(self.routes.draining()))
        if path == "/v1/observability":
            return self._error(404)
        if not self.runtime.authorize(dict(self.headers.items())):
            return self._error(401)
        if method == "POST" and path in RELOAD_PATHS and self.routes.reload is not None:
            return self._send_json(200, self.routes.reload())
        if path == "/v1/drain":
            return self._send_json(200, self.routes.drain(method == "POST"))
        if method == "GET" and path in ("/v1/models", "/models"):
            return self._send_json(200, self.routes.models())
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions"):
            return self._chat()
        self._error(404)
    def _chat(self) -> None:
        if self.routes.draining():
            return self._error(503)
        try:
            raw = self.headers.get("Content-Length", "")
            size = int(raw) if raw.isascii() and raw.isdecimal() else -1
            limit = int(self.runtime.env.get("BRIDGE_MAX_BODY_BYTES", str(DEFAULT_MAX_BODY_BYTES)))
        except ValueError:
            return self._error(413)
        if self.headers.get("Transfer-Encoding") or size > limit or not self.runtime.byte_budget.reserve(size):
            return self._error(413)
        try:
            payload = cast(object, json.loads(self.rfile.read(size)))
        except (ValueError, UnicodeError):
            return self._error(400)
        else:
            if not isinstance(payload, dict):
                return self._error(400)
            self.routes.chat(self, cast(dict[str, object], payload))
        finally:
            self.runtime.byte_budget.release(size)
    def do_GET(self) -> None: self._dispatch("GET")  # noqa: E701
    def do_POST(self) -> None: self._dispatch("POST")  # noqa: E701
