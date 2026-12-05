"""Bounded loopback ANTHROPIC_BASE_URL rewriter for Claude Haiku effort=off.

Переписывает только запросы к /v1/messages для разрешённых моделей (по умолчанию
claude-haiku-5-5), выставляя thinking={"type": "disabled"} и удаляя
output_config/context_management. Секреты, заголовки и тела не логируются.
"""

from __future__ import annotations

import atexit
import http.client
import json
import logging
import os
import ssl
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

OFF_REWRITER_ENABLED_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_ENABLED"
OFF_REWRITER_MODELS_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_MODELS"
UPSTREAM_HOST_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_HOST"
UPSTREAM_PORT_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_PORT"
UPSTREAM_SCHEME_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME"
UPSTREAM_TIMEOUT_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_TIMEOUT_S"
CHUNK_SIZE_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_CHUNK_BYTES"

_DEFAULT_MODELS = "claude-haiku-5-5"
_DEFAULT_UPSTREAM_HOST = "api.anthropic.com"
_DEFAULT_UPSTREAM_PORT = 443
_DEFAULT_UPSTREAM_SCHEME = "https"
_DEFAULT_TIMEOUT_S = 120.0
_DEFAULT_CHUNK_BYTES = 8192

_FALSY = frozenset({"0", "false", "no", "off"})
_OFF_EFFORTS = frozenset({"off", "none"})
_HOP_BY_HOP = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "proxy-connection",
    "keep-alive",
    "te",
    "trailers",
    "upgrade",
})


def is_off_rewriter_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Kill-switch BRIDGE_CLAUDE_P_OFF_REWRITER_ENABLED (default True; 0/false/no/off -> False)."""
    env = os.environ if environ is None else environ
    raw = env.get(OFF_REWRITER_ENABLED_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSY


def parse_allowed_models(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Разбирает список моделей из BRIDGE_CLAUDE_P_OFF_REWRITER_MODELS."""
    env = os.environ if environ is None else environ
    raw = env.get(OFF_REWRITER_MODELS_ENV, _DEFAULT_MODELS)
    items = [part.strip().lower() for part in str(raw or "").split(",") if part.strip()]
    return frozenset(items)


def model_matches_allowlist(model: str, allowed_models: frozenset[str]) -> bool:
    """Точное или префиксное совпадение имени модели без учёта регистра."""
    norm = str(model or "").strip().lower()
    if not norm or not allowed_models:
        return False
    return any(norm == allowed or norm.startswith(f"{allowed}-") for allowed in allowed_models)


def should_use_thinking_off_rewriter(
    model: str,
    raw_effort: str,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Активируется только при включённом флаге, модели из allowlist и effort in ('off', 'none')."""
    if not is_off_rewriter_enabled(environ):
        return False
    if str(raw_effort or "").strip().lower() not in _OFF_EFFORTS:
        return False
    return model_matches_allowlist(model, parse_allowed_models(environ))


def rewrite_anthropic_messages_body(
    raw_body: bytes,
    allowed_models: frozenset[str],
) -> tuple[bytes, bool]:
    """Переписать JSON-тело /v1/messages для разрешённой модели; иначе вернуть как есть."""
    if not raw_body or not allowed_models:
        return raw_body, False
    try:
        obj = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw_body, False
    if not isinstance(obj, dict):
        return raw_body, False
    model = obj.get("model")
    if not isinstance(model, str) or not model_matches_allowlist(model, allowed_models):
        return raw_body, False
    obj["thinking"] = {"type": "disabled"}
    obj.pop("output_config", None)
    obj.pop("context_management", None)
    return json.dumps(obj, ensure_ascii=False).encode("utf-8"), True


def merge_no_proxy(existing: str | None) -> str:
    """Добавить 127.0.0.1 и localhost в NO_PROXY без дубликатов и потери старых записей."""
    parts = [p.strip() for p in str(existing or "").split(",") if p.strip()]
    seen = {p.lower() for p in parts}
    for host in ("127.0.0.1", "localhost"):
        if host not in seen:
            parts.append(host)
            seen.add(host)
    return ",".join(parts)


def apply_rewriter_env(spawn_env: dict[str, str], rewriter_url: str) -> dict[str, str]:
    """Прописать ANTHROPIC_BASE_URL и loopback-исключения NO_PROXY в spawn_env."""
    spawn_env["ANTHROPIC_BASE_URL"] = rewriter_url
    merged = merge_no_proxy(spawn_env.get("NO_PROXY") or spawn_env.get("no_proxy"))
    spawn_env["NO_PROXY"] = merged
    spawn_env["no_proxy"] = merged
    return spawn_env


def _parse_float_env(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    return val if val > 0.0 else default


def _parse_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return val if val > 0 else default


def _resolve_upstream_target(env: Mapping[str, str]) -> tuple[str, str, int]:
    scheme = str(env.get(UPSTREAM_SCHEME_ENV, _DEFAULT_UPSTREAM_SCHEME) or _DEFAULT_UPSTREAM_SCHEME).strip().lower()
    if scheme not in ("https", "http"):
        scheme = _DEFAULT_UPSTREAM_SCHEME
    host = str(env.get(UPSTREAM_HOST_ENV, _DEFAULT_UPSTREAM_HOST) or _DEFAULT_UPSTREAM_HOST).strip().lower()
    port = _parse_int_env(env, UPSTREAM_PORT_ENV, _DEFAULT_UPSTREAM_PORT if scheme == "https" else 80)
    return scheme, host, port


def _has_custom_base_url(child_env: Mapping[str, str], control_env: Mapping[str, str]) -> bool:
    """True, если в child_env задан нестандартный ANTHROPIC_BASE_URL (не loopback и не совпадающий upstream)."""
    raw = str(child_env.get("ANTHROPIC_BASE_URL") or "").strip()
    if not raw:
        return False
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return True
    if host in ("127.0.0.1", "localhost", "::1"):
        return False
    up_scheme, up_host, up_port = _resolve_upstream_target(control_env)
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port) != (up_scheme, up_host, up_port)


def maybe_wire_thinking_off_rewriter(
    child_env: dict[str, str],
    model: str,
    raw_effort: str,
    *,
    control_env: Mapping[str, str] | None = None,
) -> bool:
    """Единая точка включения loopback-rewriter: control-plane из control_env (os.environ), fail-open при чужом ANTHROPIC_BASE_URL."""
    ctrl = os.environ if control_env is None else control_env
    if not should_use_thinking_off_rewriter(model, raw_effort, ctrl):
        return False
    if _has_custom_base_url(child_env, ctrl):
        return False
    proxy_merged = dict(ctrl)
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        if child_env.get(k):
            proxy_merged[k] = child_env[k]
    apply_rewriter_env(child_env, get_or_start_rewriter(proxy_merged))
    return True


def _resolve_proxy_url(env: Mapping[str, str], scheme: str) -> str:
    keys = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy") if scheme == "https" else ("HTTP_PROXY", "http_proxy")
    for key in keys:
        val = str(env.get(key, "") or "").strip()
        if val:
            return val
    return ""


class _RewriterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        upstream_host: str,
        upstream_port: int,
        upstream_scheme: str,
        proxy_url: str,
        timeout_s: float,
        chunk_bytes: int,
        allowed_models: frozenset[str],
    ) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.upstream_scheme = upstream_scheme
        self.proxy_url = proxy_url
        self.timeout_s = timeout_s
        self.chunk_bytes = chunk_bytes
        self.allowed_models = allowed_models
        super().__init__(server_address, _RewriterHandler)


class _RewriterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None  # никогда не логировать пути/заголовки/тела

    def _open_upstream(self) -> http.client.HTTPConnection:
        srv: _RewriterHTTPServer = self.server  # type: ignore[assignment]
        if srv.upstream_scheme == "http":
            return http.client.HTTPConnection(srv.upstream_host, srv.upstream_port, timeout=srv.timeout_s)
        ctx = ssl.create_default_context()
        if srv.proxy_url:
            parsed = urlsplit(srv.proxy_url if "://" in srv.proxy_url else f"http://{srv.proxy_url}")
            if parsed.hostname:
                p_port = parsed.port or (443 if parsed.scheme == "https" else 80)
                conn = http.client.HTTPSConnection(parsed.hostname, p_port, timeout=srv.timeout_s, context=ctx)
                conn.set_tunnel(srv.upstream_host, srv.upstream_port)
                return conn
        return http.client.HTTPSConnection(srv.upstream_host, srv.upstream_port, timeout=srv.timeout_s, context=ctx)

    def _forward(self, method: str) -> None:
        srv: _RewriterHTTPServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""
        path_only = urlsplit(self.path).path
        body = raw_body
        if method == "POST" and path_only.rstrip("/").endswith("/v1/messages"):
            body, _ = rewrite_anthropic_messages_body(raw_body, srv.allowed_models)

        fwd_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            if k.lower() not in _HOP_BY_HOP:
                fwd_headers[k] = v
        default_port = 443 if srv.upstream_scheme == "https" else 80
        fwd_headers["Host"] = srv.upstream_host if srv.upstream_port == default_port else f"{srv.upstream_host}:{srv.upstream_port}"
        if body or method in ("POST", "PUT", "PATCH"):
            fwd_headers["Content-Length"] = str(len(body))

        conn = self._open_upstream()
        try:
            conn.request(method, self.path, body=body if body else None, headers=fwd_headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in _HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read(srv.chunk_bytes)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception as exc:  # noqa: BLE001 - возвращаем 502 без утечки секретов
            _LOGGER.warning("claude_thinking_rewriter upstream error: %s", type(exc).__name__)
            try:
                msg = json.dumps({"error": {"type": "api_error", "message": f"rewriter_upstream_error:{type(exc).__name__}"}}).encode("utf-8")
                self.send_response(502, "Bad Gateway")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(msg)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(msg)
                self.wfile.flush()
            except OSError:
                pass
        finally:
            conn.close()

    def do_POST(self) -> None: self._forward("POST")
    def do_GET(self) -> None: self._forward("GET")
    def do_PUT(self) -> None: self._forward("PUT")
    def do_DELETE(self) -> None: self._forward("DELETE")
    def do_PATCH(self) -> None: self._forward("PATCH")
    def do_OPTIONS(self) -> None: self._forward("OPTIONS")


class ClaudeThinkingRewriterServer:
    """Управляемый локальный loopback-сервер переписывания thinking=disabled."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        scheme = str(env.get(UPSTREAM_SCHEME_ENV, _DEFAULT_UPSTREAM_SCHEME) or _DEFAULT_UPSTREAM_SCHEME).strip().lower()
        if scheme not in ("https", "http"):
            scheme = _DEFAULT_UPSTREAM_SCHEME
        host = str(env.get(UPSTREAM_HOST_ENV, _DEFAULT_UPSTREAM_HOST) or _DEFAULT_UPSTREAM_HOST).strip()
        port = _parse_int_env(env, UPSTREAM_PORT_ENV, _DEFAULT_UPSTREAM_PORT if scheme == "https" else 80)
        timeout_s = _parse_float_env(env, UPSTREAM_TIMEOUT_ENV, _DEFAULT_TIMEOUT_S)
        chunk_bytes = _parse_int_env(env, CHUNK_SIZE_ENV, _DEFAULT_CHUNK_BYTES)
        self._server = _RewriterHTTPServer(
            ("127.0.0.1", 0),
            upstream_host=host,
            upstream_port=port,
            upstream_scheme=scheme,
            proxy_url=_resolve_proxy_url(env, scheme),
            timeout_s=timeout_s,
            chunk_bytes=chunk_bytes,
            allowed_models=parse_allowed_models(env),
        )
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="claude-thinking-rewriter",
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def shutdown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


_SINGLETON_LOCK = threading.Lock()
_SINGLETON: ClaudeThinkingRewriterServer | None = None
_ATEXIT_REGISTERED = False


def get_or_start_rewriter(environ: Mapping[str, str] | None = None) -> str:
    """Лениво запустить singleton loopback-rewriter и вернуть его http://127.0.0.1:<port> URL."""
    global _SINGLETON, _ATEXIT_REGISTERED
    with _SINGLETON_LOCK:
        if _SINGLETON is None:
            _SINGLETON = ClaudeThinkingRewriterServer(environ)
            if not _ATEXIT_REGISTERED:
                _ = atexit.register(shutdown_rewriter)
                _ATEXIT_REGISTERED = True
        return _SINGLETON.url


def shutdown_rewriter() -> None:
    """Остановить singleton loopback-rewriter (идемпотентно)."""
    global _SINGLETON
    with _SINGLETON_LOCK:
        srv = _SINGLETON
        _SINGLETON = None
    if srv is not None:
        srv.shutdown()
