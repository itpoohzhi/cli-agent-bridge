"""Unit-ветки Фазы 4 (opencode-zen): T-ISO-I3 — 0 сокетов, 0 subprocess, 0 sleep."""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock
import pytest
from adapters.zen_adapter import ZenBackendAdapter
from adapters.zen_config import ZenConfigResolver
from adapters.zen_runtime import ZenRuntime, ZenSpawnFn, ZenSpawnOutcome, ZenSpawnRequest
from adapters.zen_state import (
    STATIC_FALLBACK_MODELS, ZEN_DENYLIST, ZEN_DEPRECATED_ALIASES, ZenAdapterState,
    ZenAdmissionState, ZenBreakerState, ZenCatalogState, ZenLeaseState,
)
from core.adapter_hooks import StartupResult
from core.backend_adapter import BackendNotSupported, Qualification, TurnContext
from core.zen_reload_route import RELOAD_PATHS, resolve_reload_handler, single_adapter_server_version

@dataclasses.dataclass
class _Clock:
    t: float = 0.0
    def __call__(self) -> float:  # noqa: E301
        return self.t
def test_reload_route_and_denylist_parity() -> None:
    class WithReload:
        def reload_models(self) -> dict[str, object]:
            return {"ok": True}
    handler = resolve_reload_handler(WithReload())
    assert handler is not None and handler() == {"ok": True}
    assert resolve_reload_handler(object()) is None
    assert single_adapter_server_version("opencode-zen") == "opencode-zen-bridge/1.0"
    assert single_adapter_server_version("agy") == "agy-bridge/1.0"
    assert RELOAD_PATHS == frozenset({"/v1/models/reload", "/models/reload"})
    mid = "glm-5.3-flash-free"
    assert mid in ZEN_DENYLIST and mid in ZEN_DEPRECATED_ALIASES
    assert ZEN_DEPRECATED_ALIASES[mid] == "deepseek-v4.1-flash-free"
    assert mid not in {spec.model_id for spec in STATIC_FALLBACK_MODELS}
def test_catalog_state_load_throttle_and_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "cat.json"
    m = [{"id": "zm-a", "context_length": 1000, "max_output": 100}, {"id": "deepseek-v4.1-flash-free", "context_length": 1000, "max_output": 100}]
    path.write_text(json.dumps({"models": m, "aliases": {"zm-alias": "zm-a"}}))
    cat = ZenCatalogState(catalog_path=path, stat_interval_s=0.0)
    assert cat.reload_now()["mode"] == "dynamic" and cat.degraded is False
    assert cat.resolve_model("zm-a") == ("zm-a", False)
    assert cat.resolve_model("zm-alias") == ("zm-a", True)
    assert cat.resolve_model("glm-5.3-flash-free") == ("deepseek-v4.1-flash-free", True)
    assert cat.resolve_model("not-a-real-model") == (None, False)
    throttled = ZenCatalogState(catalog_path=path, stat_interval_s=5.0)
    assert throttled.maybe_reload(0.0) is True
    assert throttled.maybe_reload(1.0) is False
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    path.write_text(json.dumps({"models": [{"id": "zm-b", "context_length": 1, "max_output": 1}]}))
    assert throttled.maybe_reload(10.0) is True and "zm-b" in throttled.models
    path.write_text("{not json")
    assert cat.reload_now()["mode"] == "fallback" and cat.degraded is True
    path.write_text(json.dumps({"models": [{"id": "zm-c", "context_length": 1, "max_output": 1}]}))
    assert cat.reload_now()["mode"] == "dynamic"
    link = tmp_path / "link.json"
    link.symlink_to(path)
    cat_link = ZenCatalogState(catalog_path=link, stat_interval_s=0.0)
    assert cat_link.reload_now()["mode"] == "fallback" and cat_link.degraded is True
    missing = ZenCatalogState(catalog_path=tmp_path / "absent.json", stat_interval_s=0.0)
    assert missing.maybe_reload(0.0) is False and missing.mode == "fallback"
    empty = ZenCatalogState(models={}, aliases={"ghost": "missing-target"})
    assert empty.resolve_model("ghost") == (None, False)
    only = ZenCatalogState(models={s.model_id: s for s in STATIC_FALLBACK_MODELS[:1]},
                            aliases={"ghost": "missing-target"})
    assert only.resolve_model("ghost") == (STATIC_FALLBACK_MODELS[0].model_id, True)
def test_admission_breaker_lease_state() -> None:
    adm = ZenAdmissionState(max_concurrent=1)
    assert adm.acquire() is True
    assert adm.acquire() is False and adm.rejected_overloaded == 1
    adm.release()
    assert adm.acquire(max_concurrent=5) is True
    assert adm.begin_drain() == 1
    assert adm.acquire() is False and adm.rejected_draining == 1
    adm.reset()
    assert adm.active == 0 and adm.draining is False
    clock = _Clock()
    br = ZenBreakerState(fail_threshold=2, reset_s=10.0)
    assert br.record_failure(clock()) is False
    assert br.record_failure(clock()) is True and br.is_open(clock()) is True
    clock.t = 11.0
    assert br.is_open(clock()) is False and br.failures == 0
    br2 = ZenBreakerState(fail_threshold=1, reset_s=10.0)
    assert br2.record_failure(0.0) is True
    br2.record_success()
    assert br2.is_open(0.0) is False
    until = br.quarantine_proxy("p1", 5.0, 0.0)
    assert until == 5.0 and br.is_proxy_quarantined("p1", 4.0) is True
    assert br.is_proxy_quarantined("p1", 5.5) is False and "p1" not in br.proxy_cooldowns
    leases = ZenLeaseState()
    leases.register_lease("l1", 10, session_id="s1")
    assert leases.active_pgids() == frozenset({10})
    assert leases.release_lease("l1") == 10 and leases.release_lease("l1") is None
    assert leases.active_pgids() == frozenset()
def test_config_priority_revision_and_fail_closed(tmp_path: Path) -> None:
    dyn = tmp_path / "dyn.json"
    dyn.write_text(json.dumps({"max_concurrent": 50}))
    env = {"OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT": "20"}
    resolver = ZenConfigResolver(tmp_path, env, dynamic_config_path=dyn)
    assert resolver.snapshot().max_concurrent == 50 and resolver.snapshot().revision == 1
    def bump_and_write(text: str) -> None:
        st = dyn.stat()
        os.utime(dyn, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        dyn.write_text(text)
    bump_and_write(json.dumps({"max_concurrent": 60}))
    snap2 = resolver.snapshot()
    assert snap2.max_concurrent == 60 and snap2.revision == 2
    bump_and_write("{broken")
    snap3 = resolver.snapshot()
    assert snap3.max_concurrent == 60 and snap3.revision == 2
    bump_and_write(json.dumps({"realtime_serve_enabled": "not-a-bool"}))
    assert resolver.snapshot().revision == 2
    link = tmp_path / "link.json"
    link.symlink_to(dyn)
    assert ZenConfigResolver(tmp_path, {}, dynamic_config_path=link).snapshot().max_concurrent == 128
    no_json = ZenConfigResolver(tmp_path, env, dynamic_config_path=tmp_path / "absent.json")
    assert no_json.snapshot().max_concurrent == 20
    none_proxy = ZenConfigResolver(tmp_path, {"OPENCODE_ZEN_BRIDGE_STANDALONE_PROXY": "none"})
    env2 = none_proxy.scrubbed_child_env({"OPENCODE_ZEN_BRIDGE_STANDALONE_PROXY": "none"})
    assert "OPENCODE_ZEN_BRIDGE_STANDALONE_PROXY" not in env2
    low = ZenConfigResolver(tmp_path, {"OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT": "0"})
    high = ZenConfigResolver(tmp_path, {"OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT": "9999"})
    assert low.snapshot().max_concurrent == 1 and high.snapshot().max_concurrent == 512
    secret_env = {"OPENCODE_ZEN_BRIDGE_KEY": "x", "BRIDGE_KEY": "y", "FOO_API_KEY": "z",
                  "BAR_TOKEN": "t", "BAZ_SECRET": "s", "SAFE_VAR": "ok"}
    assert ZenConfigResolver(tmp_path, secret_env).scrubbed_child_env() == {"SAFE_VAR": "ok"}
@pytest.mark.parametrize(("model_id", "transport", "realtime", "disable_file", "expected"), [
    ("google/gemini-2.5", "auto", True, False, "google_direct"),
    ("gemini-4-neon", "auto", True, False, "google_direct"),
    ("some-model", "run", True, False, "run"),
    ("some-model", "auto", False, False, "run"),
    ("some-model", "auto", True, True, "run"),
    ("some-model", "auto", True, False, "serve"),
])
def test_select_transport(tmp_path: Path, model_id: str, transport: str, realtime: bool,
                           disable_file: bool, expected: str) -> None:
    dyn = tmp_path / "dyn.json"
    dyn.write_text(json.dumps({"transport": transport, "realtime_serve_enabled": realtime}))
    resolver = ZenConfigResolver(tmp_path, {}, dynamic_config_path=dyn)
    rt = ZenRuntime(ZenAdapterState("x", tmp_path / "ns"), resolver)
    assert rt.select_transport(model_id, disable_serve_file_exists=disable_file) == expected
@pytest.mark.parametrize(("prompt_bytes", "timeout_s", "total_s", "expected"), [
    (100, 1800.0, 180.0, 1800.0), (9000, 1800.0, 180.0, 180.0), (9000, 50.0, 180.0, 50.0),
])
def test_effective_timeout_s(tmp_path: Path, prompt_bytes: int, timeout_s: float,
                              total_s: float, expected: float) -> None:
    rt = ZenRuntime(ZenAdapterState("x", tmp_path / "ns"), ZenConfigResolver(tmp_path, {}))
    snap = dataclasses.replace(rt.config_resolver.snapshot(), timeout_s=timeout_s, targeted_total_s=total_s)
    assert rt.effective_timeout_s(prompt_bytes, snap) == expected
def _runtime(tmp_path: Path, name: str, *, spawn_fn: ZenSpawnFn | None = None,
             env: dict[str, str] | None = None,
             **state_kw: object) -> tuple[ZenRuntime, ZenAdapterState]:
    state = ZenAdapterState(name, tmp_path / f"ns-{name}", **state_kw)
    rt = ZenRuntime(state, ZenConfigResolver(tmp_path, env or {}), spawn_fn=spawn_fn, clock=_Clock())
    return rt, state
def test_execute_turn_happy_streaming_and_early_stop(tmp_path: Path) -> None:
    rt, state = _runtime(tmp_path, "ok", spawn_fn=lambda req: ZenSpawnOutcome(
        ok=True, text="full", reasoning="think", chunks=("c1", "c2", "c3"),
        tool_sanitized=True, usage={"input_tokens": 1, "output_tokens": 2}))
    written: list[tuple[str, str]] = []
    activity: list[str] = []
    def sink(kind: str, text: str) -> bool:
        written.append((kind, text))
        return not (kind == "content" and text == "c2")
    ctx = TurnContext(model="big-pickle", effort="low", prompt="hi", on_activity=activity.append)
    result = rt.execute_turn(ctx, sink)
    assert result.state == "done" and result.text == "full" and result.usage.input_tokens == 1
    assert written == [("reasoning_content", "think"), ("content", "c1"), ("content", "c2")]
    assert activity == ["content", "content"]
    assert rt.last_tool_sanitized is True and state.admission.active == 0
def test_execute_turn_reasoning_reject_and_writer_none(tmp_path: Path) -> None:
    rt, _ = _runtime(tmp_path, "rr", spawn_fn=lambda req: ZenSpawnOutcome(
        ok=True, text="x", reasoning="think", chunks=("c1",)))
    written: list[tuple[str, str]] = []
    def reject_all(kind: str, text: str) -> bool:
        written.append((kind, text))
        return False
    ctx = TurnContext(model="big-pickle", effort="low", prompt="p")
    result = rt.execute_turn(ctx, reject_all)
    assert result.state == "done" and written == [("reasoning_content", "think")]
    rt2, _ = _runtime(tmp_path, "none", spawn_fn=lambda req: ZenSpawnOutcome(ok=True, text="x"))
    assert rt2.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="p"), None).state == "done"
def test_execute_turn_rejection_branches(tmp_path: Path) -> None:
    rt0, _ = _runtime(tmp_path, "mn")
    unknown = TurnContext(model="totally-unknown-xyz", effort="low", prompt="p")
    assert rt0.execute_turn(unknown, None).err == "model_not_found"
    known = TurnContext(model="big-pickle", effort="low", prompt="p")
    assert rt0.execute_turn(known, None).err == "launcher_not_configured"
    rt, state = _runtime(tmp_path, "adm", env={"OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT": "1"},
                          max_concurrent=1, cb_fail_threshold=1, cb_reset_s=100.0)
    ctx = TurnContext(model="big-pickle", effort="low", prompt="p")
    state.admission.begin_drain()
    assert rt.execute_turn(ctx, None).err == "zen_draining"
    state.admission.reset()
    assert state.admission.acquire(1) is True
    assert rt.execute_turn(ctx, None).err == "zen_overloaded"
    state.admission.release()
    state.breaker.record_failure(0.0)
    assert rt.execute_turn(ctx, None).err == "zen_circuit_open"
def test_execute_turn_releases_admission_on_spawn_exception(tmp_path: Path) -> None:
    def boom(req: ZenSpawnRequest) -> ZenSpawnOutcome:
        raise RuntimeError("down")
    rt, state = _runtime(tmp_path, "exc", spawn_fn=boom)
    with pytest.raises(RuntimeError):
        rt.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="p"), None)
    assert state.admission.active == 0
def test_execute_turn_rate_limited_and_generic_failure(tmp_path: Path) -> None:
    rt, state = _runtime(tmp_path, "rl", spawn_fn=lambda req: ZenSpawnOutcome(
        ok=False, text="", error="429", rate_limited_429=True))
    ctx = TurnContext(model="big-pickle", effort="low", prompt="p")
    result = rt.execute_turn(ctx, None)
    assert result.state == "error" and result.err == "429"
    assert state.breaker.failures == 1 and state.breaker.is_proxy_quarantined("default", 0.0)
    rt2, state2 = _runtime(tmp_path, "gen",
                            spawn_fn=lambda req: ZenSpawnOutcome(ok=False, text="", error="boom"))
    result2 = rt2.execute_turn(ctx, None)
    assert result2.err == "boom" and state2.breaker.failures == 1
    assert not state2.breaker.is_proxy_quarantined("default", 0.0)
    rt3, state3 = _runtime(tmp_path, "okrl", spawn_fn=lambda req: ZenSpawnOutcome(
        ok=True, text="x", rate_limited_429=True))
    result3 = rt3.execute_turn(ctx, None)
    assert result3.state == "done" and state3.breaker.is_open(0.0) is False
    assert state3.breaker.is_proxy_quarantined("default", 0.0) is True
def test_qualify_spawn_session_and_close_session(tmp_path: Path) -> None:
    injected = ZenBackendAdapter(runtime=ZenRuntime(
        ZenAdapterState("q1", tmp_path / "ns1"), ZenConfigResolver(tmp_path, {}),
        spawn_fn=lambda req: ZenSpawnOutcome(ok=True, text="x")))
    assert injected.qualify() == Qualification(True, "")
    missing = ZenBackendAdapter(namespace_dir=tmp_path / "ns2",
                                 env={"OPENCODE_ZEN_LAUNCHER_PATH": "definitely-not-a-real-bin-xyz"})
    assert missing.qualify() == Qualification(False, "launcher_unavailable")
    with pytest.raises(BackendNotSupported):
        injected.spawn_session(TurnContext(model="x", effort="low", prompt="p"))
    injected.close_session("anything")
    adapter = ZenBackendAdapter(namespace_dir=tmp_path / "ns")
    assert [d.name for d in adapter.lifecycle_descriptors()] == ["begin_drain", "shutdown"]
    assert resolve_reload_handler(adapter) == adapter.reload_models
    adapter.shutdown()
    rt = ZenRuntime(ZenAdapterState("h", tmp_path / "ns-h"), ZenConfigResolver(tmp_path, {}),
                     spawn_fn=lambda req: ZenSpawnOutcome(ok=True, text="x", tool_sanitized=False))
    plain = ZenBackendAdapter(runtime=rt)
    plain.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="p"), None)
    pairs = dict(plain.response_headers().as_pairs())
    assert "x-zen-tool-sanitized" not in pairs and pairs["x-zen-transport"] == "serve"
    rt2 = ZenRuntime(ZenAdapterState("h2", tmp_path / "ns-h2"), ZenConfigResolver(tmp_path, {}),
                      spawn_fn=lambda req: ZenSpawnOutcome(ok=True, text="x", tool_sanitized=True))
    sanitized = ZenBackendAdapter(runtime=rt2)
    sanitized.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="p"), None)
    assert dict(sanitized.response_headers().as_pairs())["x-zen-tool-sanitized"] == "1"
def test_namespace_lifecycle_and_startup_hook_branches(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit, via_cfg, via_rt = tmp_path / "explicit", tmp_path / "viacfg", tmp_path / "viart"
    makers: list[tuple[Callable[[], ZenBackendAdapter], Path]] = [
        (lambda: ZenBackendAdapter(namespace_dir=explicit), explicit),
        (lambda: ZenBackendAdapter(config={"namespace_dir": str(via_cfg)}), via_cfg),
        (lambda: ZenBackendAdapter(runtime=ZenRuntime(
            ZenAdapterState("r", via_rt), ZenConfigResolver(tmp_path, {}))), via_rt),
    ]
    for make, path in makers:
        adapter = make()
        assert adapter.startup().ok and path.is_dir()
        adapter.shutdown()
        assert path.is_dir()  # not owned -> survives shutdown
    created: list[Path] = []
    original = tempfile.mkdtemp
    def recording(*args: object, **kwargs: object) -> str:
        made = original(*args, **kwargs)
        created.append(Path(made))
        return made
    monkeypatch.setattr("adapters.zen_adapter.tempfile.mkdtemp", recording)
    owner = ZenBackendAdapter(backend_id="opencode-zen")
    assert created and created[0].is_dir()
    owner.shutdown()
    assert not created[0].exists()
    ns = tmp_path / "hookfail"
    bad = ZenBackendAdapter(namespace_dir=ns, startup_hook=Mock(side_effect=RuntimeError("boom")))
    result = bad.startup()
    assert result.ok is False and result.reason == "RuntimeError"
    good = ZenBackendAdapter(namespace_dir=ns)
    try:
        assert good.startup().ok is True and good.startup().ok is True
    finally:
        good.shutdown()
        bad.shutdown()
    assert good.startup() == StartupResult(ok=False, reason="adapter_shutdown")
    live = ZenBackendAdapter(namespace_dir=tmp_path / "lifecycle")
    assert live.is_healthy() is False
    assert live.startup().ok and live.is_healthy() is True
    assert live.health_details().ready is True
    assert live.begin_drain().draining is True
    assert live.is_healthy() is False and live.health_details().ready is False
    live.shutdown()
