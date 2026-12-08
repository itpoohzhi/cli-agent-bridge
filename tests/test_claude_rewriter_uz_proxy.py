"""Frozen W0 policy/transport oracles; all network endpoints are local fixtures."""
from __future__ import annotations
import base64
import http.client
import importlib
import json
import os
import socket
import socketserver
import subprocess
import threading
from time import monotonic
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, final, override
from unittest.mock import Mock
from urllib.parse import urlsplit
import pytest
from core.stdio_resident import claude_rewriter_proxy as p, claude_thinking_rewriter as facade
P = "BRIDGE_CLAUDE_P_"
A, B = "http://127.0.0.1:18080", "http://127.0.0.1:18081"
KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
def _env(root: Path, **options: str) -> dict[str, str]:
    return {"HOME": str(root), "CLAUDE_CONFIG_DIR": str(root / "config"), **{P + k: v for k, v in options.items()}}
def _settings(root: Path, value: object) -> Path:
    (path := root / "config" / "settings.json").parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps(value), encoding="utf-8")
    return path
@pytest.mark.parametrize("setting_key", KEYS)
@pytest.mark.parametrize("generic_key", KEYS[:4])
def test_policy_precedence(tmp_path: Path, setting_key: str, generic_key: str) -> None:
    env = {**_env(tmp_path, PROXY_ALLOW_GENERIC_ENV="1"), generic_key: B}
    path = _settings(tmp_path, {"env": {setting_key: A}})
    def resolve() -> p.ResolvedRewriter:
        return p.resolve_rewriter_config(p.make_rewriter_request({}, env))
    assert resolve().key.proxy == p.ProxyEndpoint("http", "127.0.0.1", 18080, None)
    env[P + "UPSTREAM_PROXY"] = B
    assert resolve().source == "explicit_env" and (endpoint := resolve().key.proxy) is not None and endpoint.port == 18081
    env[P + "UPSTREAM_PROXY"] = "broken"
    with pytest.raises(p.ClaudeProxyPolicyError, match="invalid_proxy_url"):
        resolve()
    del env[P + "UPSTREAM_PROXY"]
    path.unlink()
    assert (endpoint := resolve().key.proxy) is not None and endpoint.port == 18081
    env[P + "PROXY_ALLOW_GENERIC_ENV"] = "0"
    with pytest.raises(p.ClaudeProxyPolicyError, match="missing_required_claude_proxy"):
        resolve()
    _ = path.write_text("malformed", encoding="utf-8")
    for host in ("127.0.0.1", "localhost", "::1"):
        env[P + "UPSTREAM_HOST"] = host
        key = resolve().key
        assert key.proxy is None and key.direct_mode == "loopback"
@pytest.mark.parametrize("options,code", [({}, "missing_required_claude_proxy"), ({"UPSTREAM_SCHEME": "http"}, "missing_required_claude_proxy"), *[({"UPSTREAM_PROXY": v}, "invalid_proxy_url") for v in ("broken", "http://:80", "http://host", "http://host:0", "http://host:65536", "http://[bad:80", "http://host:80/path", "http://host:80?q=x", "http://ho st:80", "http://a@b@127.0.0.1:18080", "http://127.0.0.1:18080\n", "http://:pw@127.0.0.1:18080", "http://u%zz:pw@127.0.0.1:18080", "http://a%3Ab:pw@127.0.0.1:18080", "http://u:p%0a@127.0.0.1:18080")],*[({"UPSTREAM_PROXY": v}, "unsupported_proxy_scheme") for v in ("https://host:443", "socks5://host:80")],({"UPSTREAM_PROXY": A, "PROXY_ALLOWLIST": B}, "disallowed_proxy"), *[({"UPSTREAM_PROXY": A, "PROXY_ALLOWLIST": v}, "invalid_proxy_policy") for v in (",", "*", "http://alice:secret@host:80", "host")],({"PROXY_REQUIRE": "maybe"}, "invalid_proxy_policy"), ({"PROXY_ALLOW_GENERIC_ENV": "yes"}, "invalid_proxy_policy"), *[({"UPSTREAM_PROXY": A, name: value}, "invalid_rewriter_config") for name, value in (("REWRITER_MAX_INSTANCES", "0"), ("OFF_REWRITER_TIMEOUT_S", "nan"), ("OFF_REWRITER_CHUNK_BYTES", "-1"), ("OFF_REWRITER_POLL_INTERVAL_S", "inf"), ("OFF_REWRITER_JOIN_TIMEOUT_S", "bad"))],])
def test_policy_fail_closed(tmp_path: Path, options: dict[str, str], code: str) -> None:
    with pytest.raises(p.ClaudeProxyPolicyError, match=code):
        p.resolve_rewriter_config(p.make_rewriter_request({}, {**_env(tmp_path, **options), "NO_PROXY": "*"}))
    key = p.resolve_rewriter_config(p.make_rewriter_request({}, _env(tmp_path, PROXY_REQUIRE="0"))).key
    assert key.proxy is None and key.direct_mode == "explicit"
    _ = _settings(tmp_path, {"env": {"HTTPS_PROXY": A}, "approved": True, "checksum": "approved"})
    with pytest.raises(p.ClaudeProxyPolicyError, match="disallowed_proxy"):
        p.resolve_rewriter_config(p.make_rewriter_request({}, _env(tmp_path, PROXY_ALLOWLIST=B)))
@pytest.mark.parametrize("name,value", [("UPSTREAM_HOST", "bad host"), ("UPSTREAM_SCHEME", "ftp"), ("UPSTREAM_PORT", "70000")])
def test_invalid_target(name: str, value: str) -> None:
    assert p.resolve_target({P + "UPSTREAM_SCHEME": "http"}).port == 80 and p.resolve_target({}).port == 443
    with pytest.raises(p.ClaudeProxyPolicyError, match="^invalid_rewriter_config$"):
        p.resolve_target({P + name: value})
@pytest.mark.parametrize("timeout,proxy,code", [(0.0, None, "invalid_rewriter_config"), (10.0, None, "missing_required_claude_proxy"), (10.0, p.ProxyEndpoint("http", "127.0.0.1", 18080, "Bearer bad"), "invalid_proxy_url"), (10.0, p.ProxyEndpoint("http", "127.0.0.1", 70000, None), "invalid_proxy_url")])
def test_open_upstream_revalidates(timeout: float, proxy: p.ProxyEndpoint | None, code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http.client, "HTTPSConnection", (constructor := Mock(side_effect=AssertionError("invalid key reached transport"))))
    key = p.RewriterKey(p.UpstreamTarget("https", "api.anthropic.com", 443), proxy, frozenset(), p.RewriterIO(timeout, 8192, 0.2, 2.0), "none")
    with pytest.raises(p.ClaudeProxyPolicyError, match=f"^{code}$"):
        p.open_upstream(key)
    constructor.assert_not_called()
def test_policy_ro(tmp_path: Path) -> None:
    with pytest.raises(p.ClaudeProxyPolicyError, match="^invalid_proxy_policy$"):
        p.resolve_rewriter_config(p.RewriterRequest((), (), cast(Any, "bogus")))
    _ = _settings(tmp_path, {"env": {"HTTPS_PROXY": A, "ALIEN": "secret"}, "apiKeyHelper": "never-run"})
    child, env = {"HOME": str(tmp_path / "child")}, {**_env(tmp_path, PROXY_REQUIRE="0", PROXY_ALLOW_GENERIC_ENV="1"), "HTTPS_PROXY": B}
    with pytest.raises(p.ClaudeProxyPolicyError, match="missing_required_claude_proxy"):
        p.resolve_rewriter_config(p.make_rewriter_request(child, env, "explicit_only"))
    env[P + "UPSTREAM_PROXY"] = A
    assert (endpoint := p.resolve_rewriter_config(p.make_rewriter_request(child, env, "explicit_only")).key.proxy) is not None and endpoint.port == 18080 and child == {"HOME": str(tmp_path / "child")}
@pytest.mark.parametrize("kind", ("symlink", "directory", "fifo", "json", "array", "value", "env", "denied", "missing", "zc", "nofollow"))
def test_settings_nofollow(tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    control, child = _env(tmp_path / "control"), _env(tmp_path / "child")
    _ = _settings(tmp_path / "control", {"env": {"HTTPS_PROXY": B}})
    path = _settings(tmp_path / "child", {"env": {"HTTPS_PROXY": A}})
    if kind in ("symlink", "directory", "fifo", "missing"):
        path.unlink()
    actions = {"symlink": lambda: path.symlink_to(tmp_path / "control/config/settings.json"), "directory": path.mkdir, "fifo": lambda: os.mkfifo(path)}
    if kind in actions:
        actions[kind]()
    if kind in ("json", "array", "value", "env"):
        _ = path.write_text({"json": "{", "array": "[]", "value": '{"env":{"HTTPS_PROXY":42}}', "env": '{"env":[]}' }[kind])
    if kind == "nofollow":
        monkeypatch.setattr(os, "O_NOFOLLOW", 0)
    if kind == "denied":
        original = os.open
        def deny(file: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if str(file) == str(path):
                raise PermissionError("fixture denied")
            return original(file, flags, mode, dir_fd=dir_fd)
        monkeypatch.setattr(os, "open", deny)
    if kind in ("missing", "zc"):
        resolved = p.resolve_rewriter_config(p.make_rewriter_request(child, control))
        assert resolved.key.proxy is not None and resolved.key.proxy.port == (18081 if kind == "missing" else 18080)
    else:
        with pytest.raises(p.ClaudeProxyPolicyError, match="invalid_claude_proxy_settings"):
            p.resolve_rewriter_config(p.make_rewriter_request(child, control))
def test_facade_explicit_empty_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", {**_env(tmp_path), P + "OFF_REWRITER_MODELS": "m1"})
    assert facade.parse_allowed_models(None) == frozenset({"m1"})
    assert facade.parse_allowed_models({}) == frozenset({"claude-haiku-5-5"})
    monkeypatch.setenv(P + "UPSTREAM_HOST", "127.0.0.1")
    monkeypatch.setenv(P + "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(facade, "_REGISTRY", p.ClaudeRewriterRegistry())
    try:
        with pytest.raises(p.ClaudeProxyPolicyError, match="^missing_required_claude_proxy$"):
            _ = facade.get_or_start_rewriter({})
        assert facade.get_or_start_rewriter(None).startswith("http://127.0.0.1:")
    finally:
        facade.shutdown_rewriter()
def test_credentials_masking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    key = p.resolve_rewriter_config(p.make_rewriter_request({}, env := _env(tmp_path, UPSTREAM_PROXY=(raw := "http://alice:s3cr3t@127.0.0.1:18080")))).key
    conn = Mock(spec=http.client.HTTPSConnection)
    monkeypatch.setattr(http.client, "HTTPSConnection", Mock(return_value=conn))
    assert p.open_upstream(key) is conn
    assert conn.set_tunnel.call_args.kwargs["headers"]["Proxy-Authorization"] == "Basic " + base64.b64encode(b"alice:s3cr3t").decode()
    conn.getresponse.return_value.configure_mock(status=200, reason="OK")
    conn.getresponse.return_value.getheaders.return_value = [("X-Upstream", "ok"), ("Transfer-Encoding", "chunked")]
    conn.getresponse.return_value.read.return_value = b""
    client = http.client.HTTPConnection("127.0.0.1", urlsplit((server := facade.ClaudeThinkingRewriterServer(config=key)).url).port, timeout=3)
    try:
        client.request("POST", "/v1/messages", body=b"{}", headers={"Proxy-Authorization": "origin-secret"})
        response = client.getresponse()
        assert response.status == 200 and response.getheader("X-Upstream") == "ok" and response.getheader("Transfer-Encoding") is None and response.read() == b""
        assert "proxy-authorization" not in {h.lower() for h in conn.request.call_args.kwargs["headers"]}
        assert conn.request.call_args.kwargs["headers"]["Host"] == "api.anthropic.com"
    finally:
        _ = client.close(), server.shutdown()
    conn.close.assert_called_once()
    env[P + "PROXY_ALLOWLIST"] = B
    with pytest.raises(p.ClaudeProxyPolicyError) as caught:
        p.resolve_rewriter_config(p.make_rewriter_request({}, env))
    visible = p.mask_proxy_url(raw) + repr(key) + str(caught.value) + "".join(traceback.format_exception(caught.value)) + caplog.text
    assert all(secret not in visible for secret in ("alice", "s3cr3t"))
@final
@dataclass
class _Server:
    url: str = "http://fixture"
    closed: int = 0
    def shutdown(self) -> None:
        self.closed += 1
def test_registry_isolation_and_bound(tmp_path: Path) -> None:
    registry, env = p.ClaudeRewriterRegistry(), _env(tmp_path, UPSTREAM_PROXY=A, REWRITER_MAX_INSTANCES="12")
    servers: list[_Server] = []
    def factory(_key: p.RewriterKey) -> _Server:
        server = _Server(f"http://fixture/{len(servers)}")
        servers.append(server)
        return server
    def acquire(e: dict[str, str]) -> str:
        return registry.get_or_start(p.make_rewriter_request({}, e), factory)
    try:
        first = acquire(env)
        assert acquire(env) == first and len(servers) == 1
        for change in ({"UPSTREAM_PROXY": B}, {"UPSTREAM_PROXY": "http://u:p@127.0.0.1:18080"}, {"OFF_REWRITER_MODELS": "other"}, {"OFF_REWRITER_TIMEOUT_S": "3"}, {"UPSTREAM_HOST": "other.invalid"}, {"UPSTREAM_PROXY": "", "PROXY_REQUIRE": "0"}, {"OFF_REWRITER_CHUNK_BYTES": "64"}, {"UPSTREAM_PROXY": "http://u:q@127.0.0.1:18080"}, {"OFF_REWRITER_POLL_INTERVAL_S": "0.01"}, {"OFF_REWRITER_JOIN_TIMEOUT_S": "0.1"}, {"UPSTREAM_HOST": "localhost"}):
            assert acquire({**env, **{P + k: v for k, v in change.items()}}) != first
        assert isinstance(before := registry.snapshot_keys(), tuple) and len(before) == 12
        for change, code in (({"UPSTREAM_PROXY": "http://third:80"}, "rewriter_registry_full"), ({"REWRITER_MAX_INSTANCES": "13"}, "rewriter_registry_policy_changed"), ({"PROXY_ALLOWLIST": B}, "disallowed_proxy")):
            with pytest.raises(p.ClaudeProxyPolicyError, match=code):
                acquire({**env, **{P + k: v for k, v in change.items()}})
        assert registry.snapshot_keys() == before and not any(s.closed for s in servers)
    finally:
        registry.close_all()
def test_registry_concurrency_shutdown() -> None:
    registry, server, barrier = p.ClaudeRewriterRegistry(), _Server(), threading.Barrier(8)
    request, factory = p.make_rewriter_request({}, {P + "UPSTREAM_PROXY": A}), Mock(return_value=server)
    def acquire(_index: int) -> str:
        _ = barrier.wait(timeout=5)
        return registry.get_or_start(request, factory)
    with pytest.raises(RuntimeError, match="startup failed"):
        registry.get_or_start(request, Mock(side_effect=RuntimeError("startup failed")))
    assert registry.snapshot_keys() == ()
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert len(set(pool.map(acquire, range(8)))) == 1
        factory.assert_called_once()
    finally:
        _ = registry.close_all(), registry.close_all()
    assert server.closed == 1 and registry.snapshot_keys() == ()
    racing, entered, release, other = p.ClaudeRewriterRegistry(), threading.Event(), threading.Event(), _Server()
    def slow_factory(_key: p.RewriterKey) -> _Server:
        entered.set()
        assert release.wait(5)
        return other
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(racing.get_or_start, request, slow_factory)
        assert entered.wait(5)
        closing = pool.submit(racing.close_all)
        release.set()
        _ = pending.result(timeout=5), closing.result(timeout=5)
    assert other.closed == 1 and racing.snapshot_keys() == ()
    with pytest.raises(p.ClaudeProxyPolicyError, match="rewriter_registry_closed"):
        registry.get_or_start(request, factory)
def test_registry_shutdown_deadline(tmp_path: Path) -> None:
    registry, servers = p.ClaudeRewriterRegistry(), list[facade.ClaudeThinkingRewriterServer]()
    env = _env(tmp_path, UPSTREAM_HOST="127.0.0.1", OFF_REWRITER_POLL_INTERVAL_S="5.0", OFF_REWRITER_JOIN_TIMEOUT_S="0.05")
    def factory(key: p.RewriterKey) -> facade.ClaudeThinkingRewriterServer:
        servers.append(facade.ClaudeThinkingRewriterServer(config=key))
        return servers[-1]
    try:
        assert (port := urlsplit(registry.get_or_start(p.make_rewriter_request({}, env), factory)).port) is not None
        started = monotonic()
        registry.close_all()
        assert monotonic() - started < 0.5 and not servers[0]._thread.is_alive() and servers[0]._thread.daemon
        with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=0.2):
            pytest.fail("listener survived registry shutdown")
    finally:
        registry.close_all()
def test_hook_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import hub_shutdown_hooks as hooks
    monkeypatch.setattr(facade, "shutdown_rewriter", (called := threading.Event()).set)
    monkeypatch.setattr(hooks, "shutdown_rewriter", called.set, raising=False)
    for name in ("shutdown_claude_standby_pool", "shutdown_codex_standby_pool", "terminate_proc_groups_parallel", "spawn_registered"):
        monkeypatch.setattr(hooks, name, Mock())
    monkeypatch.setattr(hooks, "_safety_net_groups", lambda: [])
    hooks.shutdown_hub_children(Mock(), Mock(), Mock(), Mock())
    assert called.is_set()
class _Connect(socketserver.StreamRequestHandler):
    @override
    def handle(self) -> None:
        cast(_Proxy, self.server).lines.append(self.rfile.readline().decode().strip())
        _ = self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
@final
class _Proxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Connect)
        self.lines: list[str] = []
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
    def close(self) -> None:
        _ = self.shutdown(), self.server_close()
        self.thread.join(timeout=2)
        assert not self.thread.is_alive()
def _route_env(root: Path, mode: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from core.exec_profile_claude_wire import build_claude_isolated_env
    from core.stdio_resident.claude_driver import ClaudeStreamJsonDriver
    from core.stdio_resident.runtime_wire import prepare_runtime_spec
    if mode == "standby_warm":
        from core.stdio_resident import claude_standby_adapter as standby
        from core.stdio_resident.standby_pool_fsm import ProfileKey
        spawn = Mock(return_value=Mock(pid=99999999, wait=Mock(side_effect=subprocess.TimeoutExpired("fixture", 0))))
        monkeypatch.setattr(standby, "spawn_registered", spawn)
        monkeypatch.setattr(standby, "register_child", Mock())
        monkeypatch.setattr(standby, "get_process_start_time", Mock(return_value="fixture"))
        _ = standby.ClaudeStandbyAdapter(base_env_provider=lambda: dict(os.environ), settle_s=0).spawn_warm(ProfileKey("claude-p-bridge", "claude-haiku-5-5", "off", "standard", "", ""))
        return dict(cast(dict[str, str], spawn.call_args.kwargs["env"]))
    child = build_claude_isolated_env(dict(os.environ), str(root / "isolated"))
    assert child["HOME"] != os.environ["HOME"]
    iso = SimpleNamespace(active=mode == "runtime_zc", cwd=str(root), env=lambda _base: dict(child), argv=lambda argv, _model, _effort: argv)
    envelope = SimpleNamespace(model="claude-haiku-5-5", effort="off", cwd_norm=str(root), fwd_env={}, exec_plan=None)
    _, _, env = prepare_runtime_spec(ClaudeStreamJsonDriver(), envelope, ["never-spawn"], iso)
    assert env is not None
    return env
@pytest.mark.parametrize("mode", ("runtime_standard", "runtime_zc", "standby_warm"))
@pytest.mark.parametrize("upstream_scheme", ("https", "http"))
def test_l2_connect_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, upstream_scheme: str) -> None:
    _ = importlib.reload(p), importlib.reload(facade)
    with ExitStack() as stack:
        _ = stack.callback(lambda: (importlib.reload(p), importlib.reload(facade)))
        _ = stack.callback((a := _Proxy()).close)
        _ = stack.callback((b := _Proxy()).close)
        _ = stack.callback(facade.shutdown_rewriter)
        proxy_b = f"http://127.0.0.1:{b.server_address[1]}"
        _ = _settings(tmp_path, {"env": {"HTTPS_PROXY": f"http://127.0.0.1:{a.server_address[1]}"}})
        env = _env(tmp_path, UPSTREAM_HOST="origin.invalid", UPSTREAM_PORT="443" if upstream_scheme == "https" else "80", UPSTREAM_SCHEME=upstream_scheme)
        env.update({"HTTPS_PROXY": proxy_b, "HTTP_PROXY": proxy_b})
        monkeypatch.setattr(os, "environ", env)
        original = socket.create_connection
        direct: list[tuple[str, int]] = []
        allowed = {a.server_address, b.server_address}
        def guard(address: tuple[str, int], timeout: float | None = None, source_address: tuple[str, int] | None = None, *, all_errors: bool = False) -> socket.socket:
            if address not in allowed:
                direct.append(address)
                raise AssertionError("external connect forbidden before DNS")
            return original(address, timeout, source_address, all_errors=all_errors)
        monkeypatch.setattr(socket, "create_connection", guard)
        child = _route_env(tmp_path, mode, monkeypatch)
        assert (target := urlsplit(child["ANTHROPIC_BASE_URL"])).hostname == "127.0.0.1" and target.port is not None
        allowed.add((target.hostname, target.port))
        _ = stack.callback((conn := http.client.HTTPConnection(target.hostname, target.port, timeout=3)).close)
        conn.request("POST", "/v1/messages", body=b'{"model":"claude-haiku-5-5","messages":[]}', headers={"Content-Type": "application/json", "Proxy-Authorization": "must-not-reach-origin"})
        assert (response := conn.getresponse()).status == 502
        _ = response.read()
        assert a.lines == [f"CONNECT origin.invalid:{env[P + 'UPSTREAM_PORT']} HTTP/1.1"] and b.lines == [] and direct == []
