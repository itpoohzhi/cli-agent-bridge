"""Isolated Phase 2 contract gates; golden wire differences are release blockers."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hmac
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from adapters.agy_adapter import AgyBackendAdapter
from adapters.agy_config import AgyConfigResolver, AgyConfigSnapshot, classify_agy_identifier
from adapters.agy_state import FORBIDDEN_LEGACY_AGY_MODULES, STATE_OWNER_POSITIONS, AgyAdapterState, NamespaceLock, NamespaceLockError
from core.adapter_hooks import HealthDetails, LifecycleDescriptor, LifecycleOwnership, LifecyclePhase
from core.backend_adapter import AdapterRegistry, BackendAdapter
from core.engine_profile import HUB_ADAPTER_HEADER_ALLOWLIST, HubProfile, build_hub_profile, build_single_adapter_profile
from core.engine_runtime import BridgeByteBudget, EngineHTTPServer, EngineRuntime
from core.hub_shutdown_hooks import execute_lifecycle_descriptors
from core.lifecycle import HubLifecycleManager
from core.log_rotation_adapters import DynamicJsonBoolCache
from core.observability_endpoint import ObservabilityRateLimiter, serve_observability_get
from core.response_header_policy import filter_adapter_headers
from deploy.rollout_model import RolloutError
from deploy.rollout_transaction import decide_recovery

ROOT = Path(__file__).resolve().parents[1]
@pytest.fixture
def manifest() -> dict:
    return json.loads((ROOT / "architecture/phase2_manifest.json").read_text())
@pytest.fixture
def adapter(tmp_path: Path):
    instance = AgyBackendAdapter(release_root=tmp_path, namespace_dir=tmp_path / "ns", env={})
    try:
        yield instance
    finally:
        instance.shutdown()
def test_manifest_and_defaults(manifest: dict, tmp_path: Path) -> None:
    assert HubProfile().agy_in_process_enabled is False
    assert manifest["schema_version"] == "phase2-manifest/1"
    assert manifest["golden_agy_wire_snapshot"]["source_commit"] == manifest["implementation_base_commit"]
    assert manifest["state_owner_positions"] == dict(STATE_OWNER_POSITIONS)
    assert manifest["forbidden_legacy_agy_modules"] == list(FORBIDDEN_LEGACY_AGY_MODULES)
    assert len(STATE_OWNER_POSITIONS) == 47 and len(FORBIDDEN_LEGACY_AGY_MODULES) == 14
    catalog = manifest["agy_config_catalog"]
    assert len(catalog) >= 300
    assert catalog == {name: classify_agy_identifier(name).value for name in catalog}
    for number in (2, 3, 4):
        assert manifest["m_mod_crosswalk"][f"M-MOD-I{number}"]["acceptance"] == "baseline_ok AND dag_ok AND ownership_ok"
    defaults = manifest["nfr_envelopes"]["code_defaults"]
    snap = AgyConfigResolver(tmp_path, {}).snapshot()
    assert (snap.max_concurrent, snap.request_queue_size, snap.first_token_timeout_s, snap.ext_idle_timeout_s) == (
        defaults["agy_concurrency"], defaults["backlog"], defaults["first_event_s"], defaults["ext_idle_s"])
    assert (snap.resident.max_slots, snap.resident.max_rss_mb) == (defaults["resident_slots"], defaults["resident_rss_mb"])
    assert EngineHTTPServer.request_queue_size == defaults["backlog"]
def test_adapter_hooks_and_startup_rollback(adapter: AgyBackendAdapter, tmp_path: Path) -> None:
    assert BackendAdapter.startup(adapter).ok and BackendAdapter.health_details(adapter).ready
    assert BackendAdapter.begin_drain(adapter).draining
    assert not BackendAdapter.response_headers(adapter).entries
    assert BackendAdapter.lifecycle_descriptors(adapter) == ()
    assert adapter.startup().ok and adapter.startup().ok and adapter.health_details().ready
    assert adapter.response_headers().as_pairs() == ()
    assert [d.name for d in adapter.lifecycle_descriptors()] == ["begin_drain", "shutdown"]
    assert adapter.begin_drain().draining and not adapter.health_details().ready
    second = AgyBackendAdapter(release_root=tmp_path, namespace_dir=tmp_path / "ns", env={})
    try:
        result = second.startup()
        assert result.ok is False and result.reason == "namespace_locked"
        adapter.shutdown()
        assert second.startup().ok is True
    finally:
        second.shutdown()
    broken = AgyBackendAdapter(release_root=tmp_path, namespace_dir=tmp_path / "broken", env={}, startup_hook=Mock(side_effect=RuntimeError("injected")))
    try:
        assert not broken.startup().ok
        lock = NamespaceLock(tmp_path / "broken")
        try:
            lock.acquire()
        finally:
            lock.release()
    finally:
        broken.shutdown()
def test_auth_matrix_and_child_secrets(adapter: AgyBackendAdapter, tmp_path: Path) -> None:
    env = {"BRIDGE_KEY": "hub-test", "AGY_BRIDGE_KEY": "agy-test", "BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}
    hub = EngineRuntime.for_hub(AdapterRegistry(), SimpleNamespace(), env=env)
    agy = EngineRuntime.for_single_adapter(adapter, env=env)
    with patch("core.engine_profile.hmac.compare_digest", wraps=hmac.compare_digest) as compare:
        for runtime, own, other in ((hub, "hub-test", "agy-test"), (agy, "agy-test", "hub-test")):
            assert runtime.authorize({"Authorization": f"Bearer {own}"})
            assert not runtime.authorize({"Authorization": f"Bearer {other}"})
            assert not runtime.authorize({})
        assert compare.call_count >= 4
    assert AgyConfigResolver(tmp_path, {}).scrubbed_child_env(env) == {"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"}
@pytest.mark.parametrize("peer,allowed", [("::ffff:127.0.0.1", True), ("::ffff:10.0.0.1", False)])
def test_header_security(adapter: AgyBackendAdapter, peer: str, allowed: bool) -> None:
    assert HUB_ADAPTER_HEADER_ALLOWLIST == frozenset()
    result = filter_adapter_headers(build_hub_profile({}), "127.0.0.1", [("x-agy-request-id", "1")])
    assert result.dropped_batch is True and result.drop_reason == "not_in_allowlist"
    profile = build_single_adapter_profile("agy")
    assert filter_adapter_headers(profile, "127.0.0.1", [(f"x-agy-h{i}", "v") for i in range(17)]).drop_reason == "header_count_exceeded"
    safe = (("X-Agy-Tool-Cap", "2"),)
    assert bool(filter_adapter_headers(profile, peer, safe).headers) is allowed
    assert filter_adapter_headers(HubProfile(), peer, safe).dropped_batch
    batches = [safe + (("X-Agy-Request-Id", bad),) for bad in ("a\r\nb", "\0", "\x01", "\x7f")]
    batches += [safe * 17, (("X-Agy-Request-Id", "a" * 8193),), safe + (("X-Unknown", "v"),)]
    batches += [safe + ((name, "evil"),) for name in ("X-Bridge-Draining", "Retry-After", "X-Bridge-Boot-Ts")]
    for batch in batches:
        result = filter_adapter_headers(profile, peer, batch)
        assert result.dropped_batch and result.headers == ()
    runtime = EngineRuntime.for_single_adapter(adapter, env={})
    headers = runtime.collect_response_headers(peer_host=peer, draining=True, retry_after_s=5, adapter_headers=(("Retry-After", "evil"),))
    assert dict(headers) == {"X-Bridge-Draining": "true", "Retry-After": "5"}
    assert len(headers) == len({name.lower() for name, _ in headers})
def test_config_domains_reload(tmp_path: Path) -> None:
    agy, hub, p12 = [tmp_path / f"{name}.json" for name in ("agy", "hub", "p12")]
    agy.write_text('{"max_concurrent":7}')
    hub.write_text('{"max_concurrent":99,"tool_call_cap_cutoff_enabled":false}')
    p12.write_text('{"tool_call_cap_cutoff_enabled":true}')
    resolver = AgyConfigResolver(tmp_path, {"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy), "BRIDGE_DYNAMIC_CONFIG_PATH": str(hub), "BRIDGE_DYNAMIC_FLAGS_PATH": str(p12)})
    assert resolver.snapshot().max_concurrent == 7 and resolver.snapshot().tool_call_cap_cutoff_enabled
    for path in (agy, p12):
        previous, raw = resolver.snapshot(), path.read_text()
        path.write_text("{")
        result = resolver.reload()
        assert not result.ok and result.kept_previous and resolver.snapshot() is previous
        path.write_text(raw)
        assert resolver.reload().ok
    agy.write_text('{"max_concurrent":8}')
    p12.write_text('{"tool_call_cap_cutoff_enabled":false}')
    assert resolver.reload().ok
    assert resolver.snapshot().max_concurrent == 8 and not resolver.snapshot().tool_call_cap_cutoff_enabled
def test_broken_agy_json_fallback_keeps_startup_env_overrides(tmp_path: Path) -> None:
    agy = tmp_path / "agy.json"
    agy.write_text("{")
    env = {"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy), "AGY_MAX_CONCURRENT": "9"}
    snap = AgyConfigResolver(tmp_path, env).snapshot()
    # Битый JSON -> env-only резолв: startup-override владельца не теряется.
    assert snap.max_concurrent == 9
    assert snap.revision == 1 and snap.chunk_framing_enabled
def test_broken_json_and_invalid_env_fall_to_pure_defaults(tmp_path: Path) -> None:
    agy = tmp_path / "agy.json"
    agy.write_text("{")
    env = {"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy), "AGY_MAX_CONCURRENT": "not-an-int"}
    defaults = AgyConfigSnapshot(revision=1, dynamic_config_path=tmp_path, p12_flags_path=None)
    snap = AgyConfigResolver(tmp_path, env).snapshot()
    assert snap.max_concurrent == defaults.max_concurrent
    assert snap.revision == 1
def test_chunk_framing_flag_json_wins_over_env(tmp_path: Path) -> None:
    agy = tmp_path / "agy.json"
    agy.write_text('{"chunk_framing_enabled": false}')
    env = {"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy)}
    assert AgyConfigResolver(tmp_path, env).snapshot().chunk_framing_enabled is False
    env_json_false_env_true = {
        "AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy),
        "AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED": "1",
    }
    assert AgyConfigResolver(tmp_path, env_json_false_env_true).snapshot().chunk_framing_enabled is False
    env_kill_switch = {"AGY_BRIDGE_LOSSLESS_CHUNK_FRAMING_ENABLED": "0"}
    assert AgyConfigResolver(tmp_path, env_kill_switch).snapshot().chunk_framing_enabled is False
    # Битый тип в JSON валит весь файл: env-only fallback возвращает дефолт (включён).
    agy.write_text('{"chunk_framing_enabled": "yes"}')
    assert AgyConfigResolver(tmp_path, {"AGY_BRIDGE_DYNAMIC_CONFIG_PATH": str(agy)}).snapshot().chunk_framing_enabled is True
@pytest.mark.parametrize("reverse", [False, True])
def test_state_isolation_and_ast(tmp_path: Path, reverse: bool) -> None:
    state_leaks = 0
    for _ in range(20):
        states = [AgyAdapterState(str(i), tmp_path / str(i)) for i in range(2)]
        try:
            for state in states:
                state.acquire_namespace()
                assert state.owner_coverage() == (47, 47)
            with pytest.raises(NamespaceLockError):
                NamespaceLock(states[0].namespace_dir).acquire()
            for state in states[::-1] if reverse else states:
                state.sessions.sessions["cid"] = state.instance_id
                state.admission.try_admit("turn", 1)
                state.probes_cache.sha_cache["key"] = state.instance_id
                state.hygiene_images.active_img_dirs.add(state.instance_id)
                state.supervisor_lossless.lossless_delivery_seq = 1
            assert states[0].sessions.sessions != states[1].sessions.sessions
            for state in states[::-1] if reverse else states:
                state.close()
                state_leaks += bool(state.sessions.sessions or state.probes_cache.sha_cache or state.admission.active_count
                                    or state.hygiene_images.active_img_dirs or state.supervisor_lossless.lossless_delivery_seq)
        finally:
            for state in states:
                state.close()
    assert state_leaks == 0
    forbidden = set(FORBIDDEN_LEGACY_AGY_MODULES) | {"HTTPServer", "BaseHTTPRequestHandler"}
    for path in (ROOT / "adapters").glob("agy_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
            names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not any(set(name.split(".")) & forbidden for name in names), (path, names)
            if isinstance(node, ast.Name):
                assert node.id not in {"HTTPServer", "BaseHTTPRequestHandler"}
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"HTTPServer", "BaseHTTPRequestHandler"}
def test_kill_switch_fresh_process(tmp_path: Path) -> None:
    script = '''import sys
from types import SimpleNamespace
from pathlib import Path
from core.backend_adapter import AdapterRegistry
from core.engine_runtime import EngineRuntime
root = Path(sys.argv[1])
def runtime(env):
    return EngineRuntime.for_hub(AdapterRegistry(), SimpleNamespace(), env=env)
assert runtime({}).resolve_in_process_agy_adapter() is None
assert not any(p.startswith("agy_") or p == "agy" for n in sys.modules for p in n.split("."))
from adapters.agy_adapter import AgyBackendAdapter
import adapters.agy_adapter as module
on = runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "true"})
module.AgyAdapter = lambda: AgyBackendAdapter(release_root=root, namespace_dir=root / "ns", env={})
a = on.resolve_in_process_agy_adapter()
assert isinstance(a, AgyBackendAdapter) and a.startup().ok
a.shutdown()
assert runtime({"BRIDGE_AGY_IN_PROCESS_ENABLED": "false"}).resolve_in_process_agy_adapter() is None
b = on.resolve_in_process_agy_adapter()
assert isinstance(b, AgyBackendAdapter) and b.startup().ok
b.shutdown()
'''
    result = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv.pop(1));" + script, str(ROOT), str(tmp_path)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert not build_hub_profile({}).agy_in_process_enabled
def test_lifecycle_race_budget_and_recovery(tmp_path: Path) -> None:
    manager = HubLifecycleManager(tmp_path, drain_timeout_s=0)
    assert manager.try_admit() and manager.replenishment_allowed()
    start, drained = threading.Barrier(9), threading.Event()
    def contend(_: int) -> int:
        start.wait(timeout=10)
        violations = 0
        for _ in range(125):
            if _ == 60:
                assert drained.wait(timeout=10)
            after = drained.is_set()
            admitted = manager.try_admit()
            violations += after and admitted
        drained.wait(timeout=10)
        assert not manager.try_admit()
        return violations
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(contend, i) for i in range(8)]
        start.wait(timeout=10)
        assert manager.begin_drain_gate() == (True, 0)
        assert manager._replenishment_blocked is True
        assert manager.replenishment_allowed() is False and manager.try_admit() is False
        drained.set()
        post_drain_admissions = sum(f.result(timeout=10) for f in futures)
    assert post_drain_admissions == 0 and not manager.replenishment_allowed()
    manager.reset()
    assert manager._replenishment_blocked is False
    with pytest.raises(RolloutError, match="phase C"):
        decide_recovery("C")
    budget = BridgeByteBudget(1073741824)
    assert all(budget.reserve(268435456) for _ in range(4)) and not budget.reserve(268435456)
    budget.release(268435456)
    assert budget.reserve(268435456)
    seen: list[str] = []
    descriptors = [LifecycleDescriptor(p.value, phase=p, hook=lambda p=p: seen.append(p.value)) for p in LifecyclePhase]
    descriptors += [LifecycleDescriptor("external", ownership=LifecycleOwnership.EXTERNAL, hook=Mock(side_effect=AssertionError))]
    assert execute_lifecycle_descriptors(descriptors[::-1], 10) == tuple(p.value for p in LifecyclePhase)
    assert seen == [p.value for p in LifecyclePhase]
def test_observability_versions_and_access_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "obs.json"
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(config))
    monkeypatch.setattr("core.observability_endpoint._FLAG_CACHE", DynamicJsonBoolCache())
    config.write_text('{"BRIDGE_LOOPBACK_OBSERVABILITY_ENABLED":false}')
    handler = SimpleNamespace(client_address=("10.0.0.1", 1), headers={}, server=SimpleNamespace(), path="/v1/observability?schema_version=unknown", _send=Mock())
    seam, limiter = SimpleNamespace(snapshot_counts=lambda: {}), ObservabilityRateLimiter(rate_per_s=0, burst=1)
    def status() -> int:
        serve_observability_get(handler, seam, config, limiter)
        return handler._send.call_args.args[0]
    assert status() == 401
    config.write_text('{"BRIDGE_LOOPBACK_OBSERVABILITY_ENABLED":true}')
    assert status() == 403
    handler.client_address = ("127.0.0.1", 1)
    assert limiter.allow(0) and status() == 429
    limiter = ObservabilityRateLimiter(rate_per_s=0, burst=1)
    assert status() == 406
    for version, keys in (("", {"schema_version", "service", "admission", "p12_pgid", "p13_rotation"}), ("2", {"schema_version", "service", "admission", "p12_pgid", "p13_rotation", "adapters"})):
        handler.path = "/v1/observability" + (f"?schema_version={version}" if version else "")
        health = HealthDetails(fields={"token": "SENTINEL", "safe": 7, "detail": "/private/SENTINEL"})
        serve_observability_get(handler, seam, config, ObservabilityRateLimiter(), adapters={"agy": health})
        assert handler._send.call_args.args[0] == 200
        payload = handler._send.call_args.args[1]
        assert set(payload) == keys and "SENTINEL" not in json.dumps(payload)
        if version == "2":
            assert payload["adapters"]["agy"]["fields"] == {"safe": 7}
def test_golden_wire_parity(adapter: AgyBackendAdapter, manifest: dict) -> None:
    assert adapter.startup().ok
    runtime = EngineRuntime.for_single_adapter(adapter, git_head_sha="test", boot_ts="1.0", env={"AGY_BRIDGE_KEY": "agy-test", "BRIDGE_KEY": "hub-test"})
    def drain(start: bool) -> dict[str, object]:
        if start:
            runtime.begin_drain_all()
        return dict(ok=True, draining=runtime.is_draining, active=0, active_http_turns=0, active_procs=0,
                    drain_completed=runtime.is_draining, state="DRAINING" if runtime.is_draining else "READY",
                    **({"started": True} if start else {}))
    handler = runtime.build_single_adapter_handler(drain_payload_fn=drain, is_draining_fn=lambda: runtime.is_draining, health_payload_fn=lambda _: dict(adapter.health_details().fields),
        models_payload_fn=lambda: dict(object="list", data=[], images=False, image_fallback={}),
        chat_handler_fn=Mock(side_effect=AssertionError("no live turns")))
    differences = []
    with EngineHTTPServer(("127.0.0.1", 0), handler, runtime=runtime) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            for label, expected in manifest["golden_agy_wire_snapshot"]["endpoints"].items():
                method, path, *_ = label.split()
                auth = {} if "no-auth" in label else {"Authorization": "Bearer " + ("hub-test" if "wrong-key" in label else "agy-test")}
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
                    conn.request(method, path, body="{" if "invalid-json" in label else "{}", headers=auth)
                    response = conn.getresponse()
                    body, headers = json.loads(response.read()), dict(response.getheaders())
                actual = dict(status=response.status, header_names=sorted(headers), body_type=type(body).__name__, body_keys=sorted(body), body_value_types={k: type(v).__name__ for k, v in body.items()})
                for key, value in actual.items():
                    if value != expected[key]:
                        differences.append((label, key, value, expected[key]))
                for key, value in expected["static_headers"].items():
                    if headers.get(key, "").split(" Python/")[0] != value.split(" Python/")[0]:
                        differences.append((label, key, headers.get(key), value))
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()
    assert not differences, json.dumps(differences, separators=(",", ":"))
