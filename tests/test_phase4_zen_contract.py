"""Сквозные контракты Фазы 4 (opencode-zen): профиль, изоляция, живой HTTP-движок."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest

from adapters.zen_adapter import ZenBackendAdapter
from adapters.zen_config import ZenConfigResolver
from adapters.zen_runtime import ZenRuntime, ZenSpawnOutcome, ZenSpawnRequest
from adapters.zen_state import ZenAdapterState, ZenNamespaceLock, ZenNamespaceLockError
from core.backend_adapter import AdapterRegistry, TurnContext
from core.engine_profile import (
    HubProfile, SingleAdapterProfile, ZEN_ADAPTER_HEADER_ALLOWLIST,
    build_hub_profile, build_single_adapter_profile, parse_zen_in_process_enabled, resolve_expected_tokens,
)
from core.engine_runtime import BridgeByteBudget, EngineHTTPServer, EngineRuntime


def test_profile_contracts() -> None:
    assert HubProfile().zen_in_process_enabled is False
    for raw, expected in (("true", True), ("1", True), ("false", False), ("", False), (None, False)):
        env = {} if raw is None else {"BRIDGE_ZEN_IN_PROCESS_ENABLED": raw}
        assert parse_zen_in_process_enabled(env) is expected
    profile = build_single_adapter_profile("opencode-zen")
    assert isinstance(profile, SingleAdapterProfile) and profile.adapter_kind == "opencode-zen"
    assert profile.auth_env_keys == ("OPENCODE_ZEN_BRIDGE_KEY",)
    assert profile.supports_v1_observability is False and profile.supports_v1_drain is True
    assert profile.adapter_header_allowlist == ZEN_ADAPTER_HEADER_ALLOWLIST
    env = {"OPENCODE_ZEN_BRIDGE_KEY": "zk", "BRIDGE_KEY": "hk"}
    assert resolve_expected_tokens(profile, env) == ("zk",)
    assert resolve_expected_tokens(HubProfile(), env) == ("hk",)
    with pytest.raises(ValueError):
        build_single_adapter_profile("unknown-kind")


def _adapter(tmp_path: Path, name: str, *, catalog_path: Path | None = None,
             spawn_fn=None) -> ZenBackendAdapter:
    state = ZenAdapterState(f"zen-{name}", tmp_path / f"ns-{name}", catalog_path=catalog_path)
    resolver = ZenConfigResolver(tmp_path, {})
    runtime = ZenRuntime(state, resolver, launcher_path="opencode-stub", spawn_fn=spawn_fn)
    return ZenBackendAdapter(runtime=runtime)


def test_m_mod_i4_instance_isolation(tmp_path: Path) -> None:
    a1 = _adapter(tmp_path, "a", catalog_path=tmp_path / "cat-a.json")
    a2 = _adapter(tmp_path, "b", catalog_path=tmp_path / "cat-b.json")
    try:
        assert a1.startup().ok and a2.startup().ok
        assert a1._state.namespace_dir != a2._state.namespace_dir
        assert a1._state.catalog.catalog_path != a2._state.catalog.catalog_path
        assert a1._state.admission.acquire()
        assert a1.active_count() == 1 and a2.active_count() == 0
        assert not a1._state.breaker.record_failure(1.0)  # fail_threshold default 1_000_000
        assert a1._state.breaker.failures == 1 and a2._state.breaker.failures == 0
        a1._state.leases.register_lease("lease-1", 123)
        assert a1._state.leases.active_pgids() == frozenset({123})
        assert a2._state.leases.active_pgids() == frozenset()
        assert a1.begin_drain().draining is True
        assert a1.health_details().ready is False and a2.health_details().ready is True
    finally:
        a1.shutdown()
        a2.shutdown()
    assert a2.health_details().ready is False  # drained independently by its own shutdown()


def test_namespace_lock_conflict_and_recovery(tmp_path: Path) -> None:
    shared = tmp_path / "shared-ns"
    raw = ZenNamespaceLock(shared)
    raw.acquire()
    with pytest.raises(ZenNamespaceLockError):
        ZenNamespaceLock(shared).acquire()
    raw.release()
    first = ZenBackendAdapter(namespace_dir=shared)
    try:
        assert first.startup().ok
        second = ZenBackendAdapter(namespace_dir=shared)
        try:
            result = second.startup()
            assert result.ok is False and result.reason == "namespace_locked"
            first.shutdown()
            assert second.startup().ok is True
        finally:
            second.shutdown()
    finally:
        first.shutdown()


def _spawn_ok(req: ZenSpawnRequest) -> ZenSpawnOutcome:
    return ZenSpawnOutcome(ok=True, text=f"echo:{req.model}", tool_sanitized=True)


def test_live_engine_runtime_single_adapter(tmp_path: Path) -> None:
    catalog = tmp_path / "zen-catalog.json"
    catalog.write_text(json.dumps({"models": [
        {"id": "zen-alpha", "context_length": 32000, "max_output": 4096}]}))
    adapter = _adapter(tmp_path, "live", catalog_path=catalog, spawn_fn=_spawn_ok)
    assert adapter.startup().ok
    env = {"OPENCODE_ZEN_BRIDGE_KEY": "zen-secret", "BRIDGE_KEY": "hub-secret"}
    runtime = EngineRuntime.for_single_adapter(
        adapter, git_head_sha="deadbeef", boot_ts="100.500", env=env, adapter_kind="opencode-zen")

    def chat(handler: BaseHTTPRequestHandler, payload: dict[str, object]) -> None:
        messages = payload.get("messages")
        prompt = ""
        if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
            prompt = str(messages[-1].get("content", ""))
        ctx = TurnContext(model=str(payload.get("model", "")), effort="low", prompt=prompt)
        result = adapter.execute_turn(ctx, None)
        status = 200 if result.state != "error" else 502
        body = json.dumps({"id": "zen-test", "choices": [{"message": {"content": result.text}}]}).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        for name, value in runtime.collect_response_headers(
                peer_host=handler.client_address[0], draining=False,
                adapter_headers=adapter.response_headers()):
            handler.send_header(name, value)
        handler.end_headers()
        _ = handler.wfile.write(body)

    def drain(start: bool) -> dict[str, object]:
        if start:
            runtime.begin_drain_all()
        return {"ok": True, "draining": runtime.is_draining}

    handler_cls = runtime.build_single_adapter_handler(
        drain_payload_fn=drain, is_draining_fn=lambda: runtime.is_draining,
        health_payload_fn=lambda draining: {**adapter.health_details().fields, "draining": draining},
        models_payload_fn=lambda: {"object": "list",
                                    "data": [{"id": m.id} for m in adapter.get_models()]},
        chat_handler_fn=chat)
    try:
        with EngineHTTPServer(("127.0.0.1", 0), handler_cls, runtime=runtime) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            try:
                port = server.server_port

                def req(method: str, path: str, token: str | None = None,
                         body: str = "{}") -> tuple[int, dict[str, str], dict[str, Any]]:
                    headers = {"Authorization": f"Bearer {token}"} if token else {}
                    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                        conn.request(method, path, body=body, headers=headers)
                        resp = conn.getresponse()
                        raw = resp.read()
                        hdrs = {name.lower(): value for name, value in resp.getheaders()}
                        return resp.status, hdrs, json.loads(raw)

                status, headers, body = req("GET", "/health")
                assert status == 200 and "opencode-zen-bridge/1.0" in headers["server"]
                assert headers["x-bridge-git-head-sha"] == "deadbeef"
                assert headers["x-bridge-boot-ts"] == "100.500"
                assert body["transport"] == "opencode-zen-cli" and "models" in body and "default_model" in body

                assert req("GET", "/v1/observability")[0] == 404
                assert req("GET", "/v1/models")[0] == 401
                assert req("GET", "/v1/models", "hub-secret")[0] == 401
                status, _, body = req("GET", "/v1/models", "zen-secret")
                assert status == 200 and body["object"] == "list"

                status, _, body = req("POST", "/v1/models/reload", "zen-secret")
                assert status == 200 and body["ok"] is True and "zen-alpha" in body["models"]

                st = catalog.stat()
                os.utime(catalog, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
                catalog.write_text(json.dumps({"models": [
                    {"id": "zen-beta", "context_length": 32000, "max_output": 4096}]}))
                status, _, body = req("POST", "/models/reload", "zen-secret")
                assert status == 200 and body["models"] == ["zen-beta"]

                status, headers, body = req(
                    "POST", "/v1/chat/completions", "zen-secret",
                    body=json.dumps({"model": "zen-beta",
                                      "messages": [{"role": "user", "content": "hi"}]}))
                assert status == 200
                assert body["choices"][0]["message"]["content"] == "echo:zen-beta"
                assert headers.get("x-zen-tool-sanitized") == "1"

                assert req("POST", "/v1/drain", "zen-secret")[0] == 200
                status, headers, body = req("GET", "/health")
                assert status == 200 and body["ok"] is False and body["draining"] is True
                assert headers.get("x-bridge-draining") == "true"
                assert req("POST", "/v1/chat/completions", "zen-secret")[0] == 503
            finally:
                server.shutdown()
                worker.join(timeout=5)
                assert not worker.is_alive()
    finally:
        adapter.shutdown()


@pytest.mark.parametrize("via_env", [True, False])
def test_default_catalog_and_reload(tmp_path: Path, via_env: bool) -> None:
    cat = tmp_path / "catalog.json"
    def write(mid: str) -> None:
        _ = cat.write_text(json.dumps({"models": [{"id": mid, "context_length": 32000, "max_output": 4096}]}))
    write("zen-alpha")
    adapter = ZenBackendAdapter(env={"OPENCODE_ZEN_CATALOG_PATH": str(cat)} if via_env else {},
                                config={} if via_env else {"catalog_path": str(cat)})
    try:
        assert [m.id for m in adapter.get_models()] == ["zen-alpha"]
        write("zen-beta")
        assert adapter.reload_models()["models"] == ["zen-beta"]
        assert [m.id for m in adapter.get_models()] == ["zen-beta"]
    finally:
        adapter.close()
    assert adapter.execute_turn(TurnContext(model="zen-beta", effort="low", prompt="hi"), None).err == "zen_closed"


def test_default_subprocess(tmp_path: Path) -> None:
    wrapper = tmp_path / "launcher"
    _ = wrapper.write_text(f"#!{sys.executable}\nimport sys\nprint(sys.stdin.read())\n")
    wrapper.chmod(0o700)
    state = ZenAdapterState("subprocess", tmp_path / "ns")
    rt = ZenRuntime(state, ZenConfigResolver(tmp_path, {}), launcher_path=str(wrapper))
    ctx = TurnContext(model="big-pickle", effort="low", prompt="hello stdin")
    assert rt.execute_turn(ctx, None).text == "hello stdin\n"
    assert not state.leases.active_pgids() and state.admission.active == 0
    rt.launcher_path = str(tmp_path / "missing")
    assert rt.execute_turn(ctx, None).err == "launcher_unavailable"


def test_quarantine_post_spawn_clock(tmp_path: Path) -> None:
    now = [100.0]
    calls: list[str] = []
    def spawn(req: ZenSpawnRequest) -> ZenSpawnOutcome:
        calls.append(req.proxy_id)
        now[0] += 10
        return ZenSpawnOutcome(ok=False, text="", rate_limited_429=True)
    state = ZenAdapterState("clock", tmp_path / "ns", cb_fail_threshold=1, cb_reset_s=20)
    rt = ZenRuntime(state, ZenConfigResolver(tmp_path, {"OPENCODE_ZEN_PROXY_QUOTA_COOLDOWN_S": "30"}),
                    spawn_fn=spawn, clock=lambda: now[0])
    ctx = TurnContext(model="big-pickle", effort="low", prompt="hi")
    assert rt.execute_turn(ctx, None).state == "error"
    assert state.breaker.opened_at == 110 and state.breaker.proxy_cooldowns["default"] == 140
    now[0] = 131
    assert rt.execute_turn(ctx, None).err == "zen_proxy_quarantined"
    assert len(calls) == 1 and state.admission.active == 0
    now[0] = 140
    assert rt.execute_turn(ctx, None).state == "error" and len(calls) == 2


def test_zen_runtime_kill_switch(tmp_path: Path) -> None:
    for enabled in (False, True):
        made: list[ZenBackendAdapter] = []
        def factory() -> ZenBackendAdapter:
            adapter = ZenBackendAdapter(namespace_dir=tmp_path / "ns", env={})
            made.append(adapter)
            return adapter
        env = {"BRIDGE_ZEN_IN_PROCESS_ENABLED": str(enabled).lower()}
        rt = EngineRuntime(build_hub_profile(env), AdapterRegistry(), "", "", BridgeByteBudget(1024), env,
                           zen_factory=factory)
        rt.start()
        rt.start()
        try:
            assert (rt.zen_adapter is not None) is enabled and len(made) == int(enabled)
            if enabled:
                assert made[0].is_healthy()
                _ = rt.begin_drain_all()
                assert not made[0].is_healthy()
        finally:
            rt.close()
        if enabled:
            assert made[0]._closed
    script = ("import sys; from types import SimpleNamespace; "
              "from core.backend_adapter import AdapterRegistry; from core.engine_runtime import EngineRuntime; "
              "r=EngineRuntime.for_hub(AdapterRegistry(), SimpleNamespace(), env={}); r.start(); "
              "assert r.zen_adapter is None; assert 'adapters.zen_adapter' not in sys.modules")
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
