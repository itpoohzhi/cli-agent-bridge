"""Bounded loopback ANTHROPIC_BASE_URL rewriter for Claude Haiku effort=off.

Переписывает только запросы к /v1/messages для разрешённых моделей (по умолчанию
claude-haiku-5-5), выставляя thinking={"type": "disabled"} и удаляя
output_config/context_management. Секреты, заголовки и тела не логируются.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit

from core.stdio_resident.claude_rewriter_proxy import (
    HOP_BY_HOP_HEADERS, ClaudeRewriterRegistry, RewriterKey, RewriterRequest,
    SettingsMode, make_rewriter_request, open_upstream, parse_models, resolve_rewriter_config,
    resolve_target,
)

_LOGGER = logging.getLogger(__name__)

OFF_REWRITER_ENABLED_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_ENABLED"
OFF_REWRITER_MODELS_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_MODELS"
UPSTREAM_HOST_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_HOST"
UPSTREAM_PORT_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_PORT"
UPSTREAM_SCHEME_ENV = "BRIDGE_CLAUDE_P_UPSTREAM_SCHEME"
UPSTREAM_TIMEOUT_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_TIMEOUT_S"
CHUNK_SIZE_ENV = "BRIDGE_CLAUDE_P_OFF_REWRITER_CHUNK_BYTES"

_FALSY = frozenset({"0", "false", "no", "off"})
_OFF_EFFORTS = frozenset({"off", "none"})
_HOP_BY_HOP = HOP_BY_HOP_HEADERS


def is_off_rewriter_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Kill-switch BRIDGE_CLAUDE_P_OFF_REWRITER_ENABLED (default True; 0/false/no/off -> False)."""
    env = os.environ if environ is None else environ
    raw = env.get(OFF_REWRITER_ENABLED_ENV)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSY


def parse_allowed_models(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Разбирает список моделей из BRIDGE_CLAUDE_P_OFF_REWRITER_MODELS."""
    return parse_models(os.environ if environ is None else environ)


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
    target = resolve_target(control_env)
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port) != (target.scheme, target.host, target.port)


def maybe_wire_thinking_off_rewriter(
    child_env: dict[str, str],
    model: str,
    raw_effort: str,
    *,
    control_env: Mapping[str, str] | None = None,
    settings_mode: SettingsMode = "standard",
) -> bool:
    """Единая точка включения loopback-rewriter: control-plane из control_env (os.environ), fail-open при чужом ANTHROPIC_BASE_URL."""
    ctrl = os.environ if control_env is None else control_env
    if not should_use_thinking_off_rewriter(model, raw_effort, ctrl):
        return False
    if _has_custom_base_url(child_env, ctrl):
        return False
    request = make_rewriter_request(child_env, ctrl, settings_mode)
    _ = apply_rewriter_env(child_env, get_or_start_rewriter(request))
    return True


class _RewriterHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], config: RewriterKey) -> None:
        self.config: RewriterKey = config
        super().__init__(server_address, _RewriterHandler)


class _RewriterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None  # никогда не логировать пути/заголовки/тела

    def _forward(self, method: str) -> None:
        srv = cast(_RewriterHTTPServer, self.server)
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""
        path_only = urlsplit(self.path).path
        body = raw_body
        if method == "POST" and path_only.rstrip("/").endswith("/v1/messages"):
            body, _ = rewrite_anthropic_messages_body(raw_body, srv.config.models)

        fwd_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            if k.lower() not in _HOP_BY_HOP:
                fwd_headers[k] = v
        default_port = 443 if srv.config.target.scheme == "https" else 80
        fwd_headers["Host"] = srv.config.target.host if srv.config.target.port == default_port else f"{srv.config.target.host}:{srv.config.target.port}"
        if body or method in ("POST", "PUT", "PATCH"):
            fwd_headers["Content-Length"] = str(len(body))

        conn: http.client.HTTPConnection | None = None
        try:
            conn = open_upstream(srv.config)
            conn.request(method, self.path, body=body if body else None, headers=fwd_headers)
            self._send_upstream_response(conn.getresponse(), srv.config.io.chunk_bytes)
        except Exception as exc:  # noqa: BLE001 - возвращаем 502 без утечки секретов
            self._send_upstream_error(exc)
        finally:
            if conn is not None:
                conn.close()

    def _send_upstream_response(self, resp: http.client.HTTPResponse, chunk_bytes: int) -> None:
        self.send_response(resp.status, resp.reason)
        for k, v in resp.getheaders():
            if k.lower() not in _HOP_BY_HOP:
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        while chunk := resp.read(chunk_bytes):
            self.wfile.write(chunk)
            self.wfile.flush()

    def _send_upstream_error(self, exc: Exception) -> None:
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

    def do_POST(self) -> None: self._forward("POST")
    def do_GET(self) -> None: self._forward("GET")
    def do_PUT(self) -> None: self._forward("PUT")
    def do_DELETE(self) -> None: self._forward("DELETE")
    def do_PATCH(self) -> None: self._forward("PATCH")
    def do_OPTIONS(self) -> None: self._forward("OPTIONS")


class ClaudeThinkingRewriterServer:
    """Управляемый локальный loopback-сервер переписывания thinking=disabled."""

    def __init__(self, environ: Mapping[str, str] | None = None, *, config: RewriterKey | None = None) -> None:
        if config is None:
            config = resolve_rewriter_config(make_rewriter_request({}, os.environ if environ is None else environ)).key
        self._config = config
        self._server = _RewriterHTTPServer(("127.0.0.1", 0), config)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": min(self._config.io.poll_interval_s, self._config.io.join_timeout_s / 4.0)},
            name="claude-thinking-rewriter",
            daemon=True,
        )
        try:
            self._thread.start()
        except Exception:
            self._server.server_close()
            raise

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def shutdown(self) -> None:
        try:
            self._server.shutdown()
        finally:
            try:
                self._server.server_close()
            finally:
                self._thread.join(timeout=self._config.io.join_timeout_s)


_REGISTRY = ClaudeRewriterRegistry()


def get_or_start_rewriter(environ: Mapping[str, str] | RewriterRequest | None = None) -> str:
    """Acquire a loopback URL pinned to the validated effective configuration."""
    request = environ if isinstance(environ, RewriterRequest) else make_rewriter_request({}, os.environ if environ is None else environ)
    return _REGISTRY.get_or_start(request, lambda key: ClaudeThinkingRewriterServer(config=key))


def shutdown_rewriter() -> None:
    """Terminal, idempotent shutdown of every owned loopback server."""
    _REGISTRY.close_all()
