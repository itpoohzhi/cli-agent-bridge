"""Регрессии конкурентных ходов и владения subprocess Фазы 4."""
from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from adapters.zen_adapter import ZenBackendAdapter
from adapters.zen_config import ZenConfigResolver
from adapters.zen_runtime import ZenRuntime, ZenSpawnOutcome, ZenSpawnRequest
from adapters.zen_state import ZenAdapterState
from core.backend_adapter import AdapterRegistry, TurnContext
from core.engine_runtime import EngineRuntime


def test_thread_local_metadata(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)
    rt = ZenRuntime(ZenAdapterState("threads", tmp_path / "ns"), ZenConfigResolver(tmp_path, {}),
                    spawn_fn=lambda req: ZenSpawnOutcome(ok=True, text="ok", tool_sanitized=req.prompt == "yes"))
    adapter = ZenBackendAdapter(runtime=rt)
    def turn(model: str, prompt: str) -> dict[str, str]:
        assert adapter.execute_turn(TurnContext(model=model, effort="low", prompt=prompt), None).state == "done"
        _ = barrier.wait(timeout=5)
        return dict(adapter.response_headers().as_pairs())
    # Google transport selection is checked independently of catalog validation.
    _ = rt.state.catalog.models.setdefault("gemini-local", next(iter(rt.state.catalog.models.values())))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(turn, "big-pickle", "yes")
        second = pool.submit(turn, "gemini-local", "no")
        a, b = first.result(timeout=10), second.result(timeout=10)
    assert a["x-zen-transport"] == "serve" and a["x-zen-tool-sanitized"] == "1"
    assert b["x-zen-transport"] == "google_direct" and "x-zen-tool-sanitized" not in b
    adapter.close()


def test_single_snapshot_per_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = ZenConfigResolver(tmp_path, {})
    snap = dataclasses.replace(resolver.snapshot(), transport="run", timeout_s=13, standalone_proxy="none")
    snapshot = Mock(side_effect=[snap, dataclasses.replace(snap, transport="serve", timeout_s=99)])
    monkeypatch.setattr(resolver, "snapshot", snapshot)
    requests: list[ZenSpawnRequest] = []
    def spawn(req: ZenSpawnRequest) -> ZenSpawnOutcome:
        requests.append(req)
        return ZenSpawnOutcome(ok=True, text="ok")
    rt = ZenRuntime(ZenAdapterState("snapshot", tmp_path / "ns"), resolver, spawn_fn=spawn)
    assert rt.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="hi"), None).state == "done"
    assert snapshot.call_count == 1
    assert requests[0].transport == "run" and requests[0].timeout_s == 13


def test_close_failure_still_cleans(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ZenBackendAdapter(env={})
    ns = adapter._state.namespace_dir
    monkeypatch.setattr(adapter._state, "close", Mock(side_effect=RuntimeError("close failed")))
    with pytest.raises(RuntimeError, match="close failed"):
        adapter.close()
    assert adapter._closed and not ns.exists()
    assert adapter.execute_turn(TurnContext(model="big-pickle", effort="low", prompt="hi"), None).err == "zen_closed"


def test_default_loader_and_configured_limits(tmp_path: Path) -> None:
    runtime = EngineRuntime.for_hub(AdapterRegistry(), object(), env={"BRIDGE_ZEN_IN_PROCESS_ENABLED": "true"})
    try:
        runtime.start()
        assert isinstance(runtime.zen_adapter, ZenBackendAdapter) and runtime.zen_adapter.is_healthy()
    finally:
        runtime.close()
    adapter = ZenBackendAdapter(namespace_dir=tmp_path / "ns", env={
        "OPENCODE_ZEN_BRIDGE_MAX_CONCURRENT": "3", "OPENCODE_ZEN_BRIDGE_CB_FAIL_THRESHOLD": "2",
        "OPENCODE_ZEN_BRIDGE_CB_RESET_S": "17", "OPENCODE_ZEN_TERMINATE_GRACE_S": "0.2"})
    try:
        assert adapter._state.admission.max_concurrent == 3
        assert adapter._state.breaker.fail_threshold == 2 and adapter._state.breaker.reset_s == 17
        assert adapter._config_resolver.snapshot().terminate_grace_s == 0.2
    finally:
        adapter.close()


@pytest.mark.parametrize(("code", "error", "rate_limited"), [
    ("import sys; sys.stderr.write('FreeUsageLimitError'); sys.exit(1)", "zen_exit_1", True),
    ("import sys; sys.stderr.write('429'); sys.exit(2)", "zen_exit_2", True),
    ("import sys; sys.exit(3)", "zen_exit_3", False),
    ("import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.pause()", "zen_timeout", False),
])
def test_subprocess_failure_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                    code: str, error: str, rate_limited: bool) -> None:
    state = ZenAdapterState("process", tmp_path / "ns")
    rt = ZenRuntime(state, ZenConfigResolver(tmp_path, {}))
    popen = Mock(wraps=subprocess.Popen)
    monkeypatch.setattr("adapters.zen_runtime.subprocess.Popen", popen)
    register = Mock(wraps=state.leases.register_lease)
    monkeypatch.setattr(type(state.leases), "register_lease", register)
    req = ZenSpawnRequest((sys.executable, "-c", code), {}, "", "big-pickle", "run", 0.5, "p", 0.05)
    result = rt._run_subprocess(req)
    assert not result.ok and result.error == error and result.rate_limited_429 is rate_limited
    assert result.status_code == (504 if error == "zen_timeout" else 502)
    assert not state.leases.active_pgids() and register.call_count == 1
    pid = register.call_args.args[1]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
