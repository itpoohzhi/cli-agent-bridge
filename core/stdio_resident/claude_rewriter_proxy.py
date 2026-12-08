"""Frozen egress policy and keyed lifetime owner for the active rewriter."""
from __future__ import annotations

import atexit
import base64
import http.client
import ipaddress
import json
import math
import os
import re
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, cast
from urllib.parse import unquote, urlsplit

from core.zero_canon_fs import read_regular_file_nofollow

SettingsMode = Literal["standard", "explicit_only"]
EnvItems = tuple[tuple[str, str], ...]
_P = "BRIDGE_CLAUDE_P_"
_PROXY_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
HOP_BY_HOP_HEADERS = frozenset(("host", "content-length", "transfer-encoding", "connection", "proxy-connection", "keep-alive", "te", "trailer", "trailers", "upgrade", "proxy-authorization", "proxy-authenticate"))
@dataclass(frozen=True, slots=True)
class UpstreamTarget:
    scheme: Literal["http", "https"]
    host: str
    port: int
@dataclass(frozen=True, slots=True)
class ProxyEndpoint:
    scheme: Literal["http"]
    host: str
    port: int
    authorization: str | None = field(repr=False)
@dataclass(frozen=True, slots=True)
class RewriterIO:
    timeout_s: float
    chunk_bytes: int
    poll_interval_s: float
    join_timeout_s: float
@dataclass(frozen=True, slots=True)
class RewriterKey:
    target: UpstreamTarget
    proxy: ProxyEndpoint | None
    models: frozenset[str]
    io: RewriterIO
    direct_mode: Literal["none", "loopback", "explicit"]

@dataclass(frozen=True, slots=True)
class RewriterRequest:
    child_env: EnvItems = field(repr=False)
    control_env: EnvItems = field(repr=False)
    settings_mode: SettingsMode

@dataclass(frozen=True, slots=True)
class ResolvedRewriter:
    key: RewriterKey
    source: str
    max_instances: int

class RewriterServer(Protocol):
    @property
    def url(self) -> str: ...
    def shutdown(self) -> None: ...

ServerFactory = Callable[[RewriterKey], RewriterServer]

class ClaudeProxyPolicyError(RuntimeError):
    """Only a stable, secret-free policy code crosses the boundary."""

def make_rewriter_request(child_env: Mapping[str, str], control_env: Mapping[str, str], settings_mode: SettingsMode = "standard") -> RewriterRequest:
    return RewriterRequest(tuple(child_env.items()), tuple(control_env.items()), settings_mode)

def _host(raw: str) -> str:
    if not raw or any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in raw):
        raise ValueError
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        host = raw.encode("idna").decode("ascii").lower()
        if len(host) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.rstrip(".").split(".")):
            raise ValueError from None
        return host

def _number(env: Mapping[str, str], name: str, fallback: int | float) -> int | float:
    try:
        raw = env.get(_P + name, "").strip()
        value = (int(raw) if isinstance(fallback, int) else float(raw)) if raw else fallback
        if not math.isfinite(value) or value <= 0:
            raise ValueError
        return value
    except (ValueError, OverflowError):
        raise ClaudeProxyPolicyError("invalid_rewriter_config") from None

def resolve_target(env: Mapping[str, str]) -> UpstreamTarget:
    try:
        scheme = (env.get(_P + "UPSTREAM_SCHEME") or "https").strip().lower()
        if scheme not in ("http", "https"):
            raise ValueError
        host = _host(env.get(_P + "UPSTREAM_HOST") or "api.anthropic.com")
        port = int(_number(env, "UPSTREAM_PORT", 443 if scheme == "https" else 80))
        if port > 65535:
            raise ValueError
        return UpstreamTarget(scheme, host, port)
    except (ValueError, UnicodeError):
        raise ClaudeProxyPolicyError("invalid_rewriter_config") from None

def parse_models(env: Mapping[str, str]) -> frozenset[str]:
    return frozenset(p.strip().lower() for p in env.get(_P + "OFF_REWRITER_MODELS", "claude-haiku-5-5").split(",") if p.strip())

def _proxy(raw: str, allowlist: bool = False) -> ProxyEndpoint:
    try:
        parsed = urlsplit(raw)
        if any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in raw) or "://" not in raw or parsed.netloc.count("@") > 1:
            raise ValueError
        host, port = _host(parsed.hostname or ""), parsed.port
        if port is None or not 1 <= port <= 65535 or parsed.path not in ("", "/") or "?" in raw or "#" in raw:
            raise ValueError
        auth = _authorization(parsed.username, parsed.password)
        if allowlist and (auth is not None or parsed.path):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ClaudeProxyPolicyError("invalid_proxy_url") from None
    if parsed.scheme != "http":
        raise ClaudeProxyPolicyError("unsupported_proxy_scheme") from None
    return ProxyEndpoint("http", host, port, auth)

def _authorization(user: str | None, password: str | None) -> str | None:
    if user is None:
        return None
    if not user or re.search(r"%(?![0-9a-fA-F]{2})", user + (password or "")):
        raise ValueError
    decoded = unquote(user, errors="strict"), unquote(password or "", errors="strict")
    if ":" in decoded[0] or any(ord(c) < 32 or ord(c) == 127 for c in "".join(decoded)):
        raise ValueError
    return "Basic " + base64.b64encode(":".join(decoded).encode()).decode("ascii")

def mask_proxy_url(raw: str) -> str:
    try:
        endpoint = _proxy(raw)
        host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
        return f"{endpoint.scheme}://{host}:{endpoint.port}"
    except ClaudeProxyPolicyError:
        return "<redacted-proxy-url>"

def _policy(env: Mapping[str, str]) -> tuple[bool, bool, frozenset[ProxyEndpoint]]:
    required = (env.get(_P + "PROXY_REQUIRE") or "1").strip().lower() or "1"
    generic = (env.get(_P + "PROXY_ALLOW_GENERIC_ENV") or "0").strip() or "0"
    if required not in ("1", "true", "yes", "on", "0", "false", "no", "off") or generic not in ("0", "1"):
        raise ClaudeProxyPolicyError("invalid_proxy_policy")
    raw = env.get(_P + "PROXY_ALLOWLIST", "").strip()
    try:
        entries = tuple(v.strip() for v in raw.split(",") if v.strip())
        allowed = frozenset(_proxy(v if "://" in v else "http://" + v, True) for v in entries)
        if raw and not allowed:
            raise ClaudeProxyPolicyError("invalid_proxy_policy")
    except ClaudeProxyPolicyError:
        raise ClaudeProxyPolicyError("invalid_proxy_policy") from None
    return required in ("1", "true", "yes", "on"), generic == "1", allowed

def _settings_paths(child: Mapping[str, str], control: Mapping[str, str]) -> tuple[Path, ...]:
    paths = [Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json" for env in (child, control) if env.get("CLAUDE_CONFIG_DIR")]
    if not child.get("CLAUDE_CONFIG_DIR") and child.get("HOME") and child.get("HOME") == control.get("HOME"):
        paths.append(Path(child["HOME"]) / ".claude/settings.json")
    if control.get("HOME"):
        paths.append(Path(control["HOME"]) / ".claude/settings.json")
    return tuple(dict.fromkeys(paths))

def _settings_proxy(path: Path) -> str:
    try:
        if not getattr(os, "O_NOFOLLOW", 0):
            raise ValueError
        obj = cast(object, json.loads(read_regular_file_nofollow(path).decode("utf-8")))
        if not isinstance(obj, dict):
            raise ValueError
        env = cast(dict[str, object], obj).get("env", {})
        if not isinstance(env, dict):
            raise ValueError
        for key in _PROXY_KEYS:
            value = cast(dict[str, object], env).get(key, "")
            if not isinstance(value, str):
                raise ValueError
            if value.strip():
                return value
        return ""
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise ClaudeProxyPolicyError("invalid_claude_proxy_settings") from None

def _candidate(request: RewriterRequest, generic: bool) -> tuple[str, str]:
    child, control = dict(request.child_env), dict(request.control_env)
    if (raw := control.get(_P + "UPSTREAM_PROXY", "")).strip():
        return raw, "explicit_env"
    if request.settings_mode == "explicit_only":
        raise ClaudeProxyPolicyError("missing_required_claude_proxy")
    if request.settings_mode != "standard":
        raise ClaudeProxyPolicyError("invalid_proxy_policy")
    for path in _settings_paths(child, control):
        if raw := _settings_proxy(path):
            return raw, "claude_settings"
    for env in ((control, child) if generic else ()):
        for key in _PROXY_KEYS[:4]:
            if (raw := env.get(key, "")).strip():
                return raw, "generic_env"
    return "", "direct_explicitly_allowed"

def resolve_rewriter_config(request: RewriterRequest) -> ResolvedRewriter:
    env = dict(request.control_env)
    target = resolve_target(env)
    io = RewriterIO(float(_number(env, "OFF_REWRITER_TIMEOUT_S", 120.0)), int(_number(env, "OFF_REWRITER_CHUNK_BYTES", 8192)), float(_number(env, "OFF_REWRITER_POLL_INTERVAL_S", 0.2)), float(_number(env, "OFF_REWRITER_JOIN_TIMEOUT_S", 2.0)))
    maximum = int(_number(env, "REWRITER_MAX_INSTANCES", 8))
    if target.host in _LOOPBACK:
        return ResolvedRewriter(RewriterKey(target, None, parse_models(env), io, "loopback"), "direct_loopback_upstream", maximum)
    required, generic, allowed = _policy(env)
    raw, source = _candidate(request, generic)
    if not raw and required:
        raise ClaudeProxyPolicyError("missing_required_claude_proxy")
    proxy = _proxy(raw) if raw else None
    if proxy and allowed and ProxyEndpoint(proxy.scheme, proxy.host, proxy.port, None) not in allowed:
        raise ClaudeProxyPolicyError("disallowed_proxy")
    return ResolvedRewriter(RewriterKey(target, proxy, parse_models(env), io, "none" if proxy else "explicit"), source, maximum)

def _validate_key(config: RewriterKey) -> None:
    target, proxy = config.target, config.proxy
    env = {_P + "UPSTREAM_SCHEME": target.scheme, _P + "UPSTREAM_HOST": target.host, _P + "UPSTREAM_PORT": str(target.port)}
    if resolve_target(env) != target or any(not math.isfinite(v) or v <= 0 for v in (config.io.timeout_s, config.io.chunk_bytes, config.io.poll_interval_s, config.io.join_timeout_s)):
        raise ClaudeProxyPolicyError("invalid_rewriter_config")
    if proxy is None:
        if not (config.direct_mode == "explicit" or config.direct_mode == "loopback" and target.host in _LOOPBACK):
            raise ClaudeProxyPolicyError("missing_required_claude_proxy")
        return
    try:
        if proxy.scheme != "http" or _host(proxy.host) != proxy.host or not 1 <= proxy.port <= 65535 or config.direct_mode != "none":
            raise ValueError
        if proxy.authorization is not None and not re.fullmatch(r"Basic [A-Za-z0-9+/]+={0,2}", proxy.authorization):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ClaudeProxyPolicyError("invalid_proxy_url") from None

def open_upstream(config: RewriterKey) -> http.client.HTTPConnection:
    _validate_key(config)
    target, proxy = config.target, config.proxy
    host, port = (proxy.host, proxy.port) if proxy else (target.host, target.port)
    if target.scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=config.io.timeout_s, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=config.io.timeout_s)
    if proxy:
        conn.set_tunnel(target.host, target.port, headers={"Proxy-Authorization": proxy.authorization} if proxy.authorization else {})
    return conn

class ClaudeRewriterRegistry:
    def __init__(self) -> None:
        self._instances: dict[RewriterKey, RewriterServer] = {}
        self._lock: threading.Lock = threading.Lock()
        self._closed: bool = False
        self._max_instances: int | None = None
        self._atexit_registered: bool = False

    def get_or_start(self, request: RewriterRequest, factory: ServerFactory) -> str:
        resolved = resolve_rewriter_config(request)
        with self._lock:
            if self._closed:
                raise ClaudeProxyPolicyError("rewriter_registry_closed")
            if self._max_instances is not None and self._max_instances != resolved.max_instances:
                raise ClaudeProxyPolicyError("rewriter_registry_policy_changed")
            if resolved.key in self._instances:
                return self._instances[resolved.key].url
            if len(self._instances) >= resolved.max_instances:
                raise ClaudeProxyPolicyError("rewriter_registry_full")
            server = factory(resolved.key)
            url = server.url
            self._instances[resolved.key] = server
            self._max_instances = resolved.max_instances
            if not self._atexit_registered:
                _ = atexit.register(self.close_all)
                self._atexit_registered = True
            return url

    def snapshot_keys(self) -> tuple[RewriterKey, ...]:
        with self._lock:
            return tuple(self._instances)

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            snapshot = tuple(self._instances.items())
            self._instances.clear()
        deadline = time.monotonic() + max((key.io.join_timeout_s for key, _ in snapshot), default=0.0)
        workers = tuple(threading.Thread(target=server.shutdown, daemon=True) for _, server in snapshot)
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
