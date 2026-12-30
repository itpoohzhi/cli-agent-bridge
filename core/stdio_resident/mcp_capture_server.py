"""Loopback HTTP MCP server and turn-scoped wire session (BND-002, M-MOD-I4, W1-C1)."""
from __future__ import annotations
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar, cast, final, override
from core.stdio_resident.mcp_tool_capture import McpToolCaptureSession, McpToolCaptureSpec
from core.stdio_resident.turn_binding import ScopedCancelBinding, TurnBindingError, TurnBindingReceipt, mint_lease_token
logger = logging.getLogger(__name__)
CancelBuilder = Callable[[Mapping[str, object]], bytes | None]

@dataclass(frozen=True, slots=True)
class TurnMcpSessionSpec:
    """Turn-scoped MCP and host-tool config (secrets redacted in repr)."""
    mcp_url: str | None = None
    bearer_token: str | None = None
    server_name: str = "bridge"
    developer_prompt: str | None = None
    suppress_host_tools: bool = False
    emulate_tools: bool = False
    clean_cli_home: bool = False
    allowed_tool_names: frozenset[str] = frozenset()
    tool_schemas_digest: str = ""
    persistent_gateway: bool = False
    gateway_kind: str = "ephemeral"
    gateway_epoch: int = 0
    @override
    def __repr__(self) -> str:
        return (f"TurnMcpSessionSpec(mcp_url=<redacted>, bearer_token=<redacted>, server_name={self.server_name!r}, "
                f"suppress_host_tools={self.suppress_host_tools!r}, emulate_tools={self.emulate_tools!r}, clean_cli_home={self.clean_cli_home!r})")

class TurnWireSessionScope:
    """Single owner of turn-scoped MCP metadata and cancel binding."""
    _var: ClassVar[ContextVar[TurnWireSessionScope | None]] = ContextVar("turn_wire_session_scope", default=None)
    def __init__(self, spec: TurnMcpSessionSpec) -> None:
        self.spec: TurnMcpSessionSpec = spec
        self._lease_token: str = mint_lease_token()
        self._cancel_binding: ScopedCancelBinding | None = None
        self._active: bool = True
    @property
    def lease_token(self) -> str:
        return self._lease_token
    def register_cancel_builder(self, builder: CancelBuilder, *, session_id: str = "") -> TurnBindingReceipt:
        if not self._active:
            raise TurnBindingError("scope_unbound")
        self._cancel_binding = ScopedCancelBinding(self._lease_token, session_id, builder)
        return self.binding_receipt()
    def binding_receipt(self) -> TurnBindingReceipt:
        kind = "persistent" if self.spec.persistent_gateway else ("none" if not self.spec.mcp_url else self.spec.gateway_kind)
        return TurnBindingReceipt(self._lease_token, self._cancel_binding.session_id if self._cancel_binding else "", kind, self.spec.gateway_epoch, self._cancel_binding is not None and self._active)
    def build_cancel_payload(self, turn_context: Mapping[str, object] | None = None, *, lease_token: str | None = None) -> bytes | None:
        if not self._active or self._cancel_binding is None:
            return None
        token = self._lease_token if lease_token is None else lease_token
        return self._cancel_binding.dispatch(turn_context if turn_context is not None else {}, active_lease_token=token)
    def unbind(self) -> None:
        self._active = False
        self._cancel_binding = None
    @classmethod
    def current(cls) -> TurnWireSessionScope | None:
        return cls._var.get()
    @classmethod
    @contextmanager
    def bind(cls, spec: TurnMcpSessionSpec) -> Generator[TurnWireSessionScope]:
        scope = cls(spec)
        token = cls._var.set(scope)
        try:
            yield scope
        finally:
            scope.unbind()
            cls._var.reset(token)

@final
class _LoopbackHttpServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

class _McpHandler(BaseHTTPRequestHandler):
    """HTTP handler bound to an owning McpLoopbackServer via class attribute."""
    owner: ClassVar[McpLoopbackServer]
    @override
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return
    def _write(self, status: int, body: bytes | None = None, *, allow: str | None = None) -> None:
        self.send_response(status)
        if allow is not None:
            self.send_header("Allow", allow)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        if status != 204:
            self.send_header("Content-Length", str(len(body or b"")))
        self.send_header("Connection", "close")
        self.end_headers()
        if body is not None:
            _ = self.wfile.write(body)
    def _json(self, status: int, payload: Mapping[str, object]) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    def _payload(self) -> dict[str, object] | None:
        raw_len = self.headers.get("Content-Length")
        try:
            n = int(raw_len) if raw_len is not None else -1
        except ValueError:
            n = -1
        if n < 0 or n > self.owner.max_request_bytes:
            self._json(413, {"error": "payload too large"})
            return None
        raw = self.rfile.read(n)
        try:
            parsed = json.loads(raw.decode("utf-8")) if len(raw) == n else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if not isinstance(parsed, dict):
            self._json(400, {"error": "invalid json payload"})
            return None
        return cast(dict[str, object], parsed)
    def do_GET(self) -> None:  # noqa: N802
        self._write(405, allow="POST, DELETE")
    def do_DELETE(self) -> None:  # noqa: N802
        ok, status = self.owner.verify_auth(self.path, self.headers.get("Authorization"))
        self._write(204 if ok else status)
    def do_POST(self) -> None:  # noqa: N802
        sess = self.owner.begin_request()
        try:
            ok, status = self.owner.verify_auth(self.path, self.headers.get("Authorization"))
            if not ok:
                self._write(status)
                return
            payload = self._payload()
            if payload is None:
                return
            if sess is None:
                s, b = self.owner.handle_unbound_rpc(payload)
                self._write(s) if b is None else self._json(s, b)
                return
            resp = sess.handle_rpc_request(payload)
            if resp.captured_tool_call and (rel := self.owner.signal_captured(sess)) is not None:
                _ = rel.wait(timeout=self.owner.cancel_wait_s)
            self._write(resp.http_status) if resp.body is None else self._json(resp.http_status, cast(Mapping[str, object], resp.body))
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            # Client closed its loopback connection (e.g. after turn/cancel): not an error.
            self.close_connection = True
            logger.debug("mcp_loopback_client_disconnected: %s", type(exc).__name__)
        finally:
            self.owner.end_request()

def _make_handler(owner: McpLoopbackServer) -> type[BaseHTTPRequestHandler]:
    return cast(type[BaseHTTPRequestHandler], type("_BoundMcpHandler", (_McpHandler,), {"owner": owner}))

@final
class McpLoopbackServer:
    """Ephemeral 127.0.0.1 HTTP loopback server for MCP tool-call capture (W1-C1 slot gateway)."""
    def __init__(self, session: McpToolCaptureSession, *, max_request_bytes: int = 1048576, cancel_wait_s: float = 2.0, coalesce_ms: int = 25, gateway_epoch: int = 0) -> None:
        self._auth_spec: McpToolCaptureSpec = session.spec
        self._active_capture: McpToolCaptureSession | None = session
        self._gateway_epoch: int = int(gateway_epoch)
        self._max_request_bytes: int = max(1, max_request_bytes)
        self._cancel_wait_s: float = max(0.0, cancel_wait_s)
        self._coalesce_ms: int = max(0, coalesce_ms)
        self._captured_event: threading.Event = threading.Event()
        self._release_event: threading.Event = threading.Event()
        self._lock: threading.Lock = threading.Lock()
        self._inflight: int = 0
        self._inflight_zero: threading.Event = threading.Event()
        self._inflight_zero.set()
        self._anomalous: bool = False
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0
    @property
    def session(self) -> McpToolCaptureSession | None: return self._active_capture
    @property
    def gateway_epoch(self) -> int: return self._gateway_epoch
    @property
    def auth_spec(self) -> McpToolCaptureSpec: return self._auth_spec
    @property
    def anomalous(self) -> bool: return self._anomalous
    @property
    def inflight_requests(self) -> int: return self._inflight
    @property
    def cancel_wait_s(self) -> float: return self._cancel_wait_s
    @property
    def max_request_bytes(self) -> int: return self._max_request_bytes
    @property
    def port(self) -> int: return self._port
    @property
    def url(self) -> str: return f"http://127.0.0.1:{self._port}{self._auth_spec.capability_path}"
    @property
    def captured_event(self) -> threading.Event: return self._captured_event
    def release_turn(self) -> None:
        with self._lock:
            self._release_event.set()
    def release(self) -> None: self.release_turn()
    def wait_for_release(self) -> bool:
        """Wait for release signal up to cancel_wait_s."""
        return self._release_event.wait(timeout=self._cancel_wait_s)
    def wait_for_coalesce(self) -> None:
        """Sleep briefly to coalesce concurrent tools/call requests."""
        if self._coalesce_ms > 0:
            time.sleep(self._coalesce_ms / 1000.0)
    def start(self) -> McpLoopbackServer:
        """Bind loopback port 0 and start serving in a daemon thread."""
        with self._lock:
            if self._httpd is not None:
                return self
            httpd = _LoopbackHttpServer(("127.0.0.1", 0), _make_handler(self))
            self._port = int(httpd.server_address[1])
            thread = threading.Thread(target=httpd.serve_forever, name="mcp-loopback", daemon=True)
            self._httpd, self._thread = httpd, thread
            thread.start()
        return self
    def close(self) -> None:
        """Idempotently release barriers, shut down HTTP server, and join thread."""
        with self._lock:
            self._release_event.set()
            httpd, thread = self._httpd, self._thread
            self._httpd, self._thread = None, None
        if httpd is not None:
            with suppress(Exception):
                httpd.shutdown()
                httpd.server_close()
        if thread is not None:
            with suppress(Exception):
                thread.join(timeout=2.0)
    def __enter__(self) -> McpLoopbackServer: return self.start()
    def __exit__(self, *_exc: object) -> None: self.close()
    @override
    def __repr__(self) -> str:
        return f"McpLoopbackServer(port={self._port}, server_name={self._auth_spec.server_name!r}, url=<redacted>)"
    def begin_request(self) -> McpToolCaptureSession | None:
        """Increment inflight counter and return the session bound at admission."""
        with self._lock:
            self._inflight += 1
            if self._inflight == 1:
                self._inflight_zero.clear()
            return self._active_capture
    def end_request(self) -> None:
        """Decrement inflight counter (handler exit)."""
        with self._lock:
            self._inflight -= 1
            if self._inflight <= 0:
                self._inflight = 0
                self._inflight_zero.set()
    def verify_auth(self, path: str, auth_header: str | None) -> tuple[bool, int]:
        """Constant-time auth check against capability_path (403) and bearer token (401)."""
        if not hmac.compare_digest(path, self._auth_spec.capability_path):
            return (False, 403)
        expected = f"Bearer {self._auth_spec.bearer_token}"
        if auth_header is None or not hmac.compare_digest(auth_header, expected):
            return (False, 401)
        return (True, 200)
    def handle_unbound_rpc(self, payload: dict[str, object]) -> tuple[int, Mapping[str, object] | None]:
        """Handle JSON-RPC when no turn capture session is bound."""
        method = str(payload.get("method", ""))
        pid = payload.get("id")
        if method == "tools/call":
            self.mark_anomalous()
            return (200, {"jsonrpc": "2.0", "id": pid, "error": {"code": -32000, "message": "no active turn capture session"}})
        if method == "initialize":
            spec = self._auth_spec
            return (200, {"jsonrpc": "2.0", "id": pid, "result": {"protocolVersion": getattr(spec, "protocol_version", "2024-11-05"), "capabilities": getattr(spec, "capabilities", {}), "serverInfo": getattr(spec, "server_info", {"name": str(spec.server_name), "version": "1.0.0"})}})
        if method == "ping":
            return (200, {"jsonrpc": "2.0", "id": pid, "result": {}})
        if method in ("notifications/initialized", "notifications/cancelled"):
            return (202, None)
        if method == "tools/list":
            return (200, {"jsonrpc": "2.0", "id": pid, "result": {"tools": []}})
        return (200, {"jsonrpc": "2.0", "id": pid, "error": {"code": -32601, "message": "method not found"}})
    def signal_captured(self, sess: McpToolCaptureSession) -> threading.Event | None:
        """Wake the turn waiter if sess is still bound; return that turn's own release event."""
        with self._lock:
            if self._active_capture is not sess:
                return None
            self._captured_event.set()
            return self._release_event
    def swap_session(self, new_session: McpToolCaptureSession | None) -> None:
        """Atomically unblock and close the previous turn, then bind (or clear) the session."""
        with self._lock:
            old = self._active_capture
            self._release_event.set()
            if old is not None and old is not new_session:
                old.close_turn()
            self._active_capture = new_session
            if new_session is not None:
                self._captured_event.clear()
                self._release_event = threading.Event()
    def wait_inflight_zero(self, timeout_s: float) -> bool:
        """Wait until no HTTP handlers are in flight."""
        return self._inflight_zero.wait(timeout=max(0.0, timeout_s))
    def mark_anomalous(self) -> None:
        """Mark this server as anomalous (unrecoverable turn state)."""
        with self._lock:
            self._anomalous = True
