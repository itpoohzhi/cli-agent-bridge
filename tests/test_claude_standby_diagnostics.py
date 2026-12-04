"""RED-тесты AD-006/OPEN-04/VER-006 для счётчиков standby, delayed-exit и сохранения settle_s."""
from __future__ import annotations

import inspect
import io
import logging
import os
import subprocess
from concurrent.futures import wait
from dataclasses import replace
from types import ModuleType
from typing import Callable

import pytest

from core.stdio_resident import claude_standby_adapter as adapter_mod
from core.stdio_resident import demand_standby_pool as pool_mod
from core.stdio_resident.standby_pool_fsm import ProfileKey, StandbyLimits


def _events_mod() -> ModuleType:
    from core.stdio_resident import standby_events

    return standby_events


def _test_profile() -> ProfileKey:
    return ProfileKey(adapter_mod.BACKEND_ID, "test-model", "medium", "zero-canon", "digest-01", "workspace")


def _wait_pool_idle(pool: pool_mod.DemandStandbyPool) -> None:
    for _ in range(10):
        futs = list(pool._futures)
        if not futs:
            break
        _ = wait(futs, timeout=5.0)


class _FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> float:
        self.now += delta_s
        return self.now


class _FakeDriver:
    def build_zero_canon_env(self, raw: dict[str, str], root: str) -> dict[str, str]:
        return {**raw, "CLAUDE_CONFIG_DIR": root}


class _FakePopen:
    def __init__(self, clock: _FakeClock, *, exit_at: float | None, exit_code: int, stderr_bytes: bytes = b"") -> None:
        self._clock = clock
        self._exit_at = exit_at
        self._exit_code = exit_code
        self.pid = 424242
        self.returncode: int | None = None
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO()
        r_fd, w_fd = os.pipe()
        if stderr_bytes:
            os.write(w_fd, stderr_bytes)
        os.close(w_fd)
        self.stderr = os.fdopen(r_fd, "rb", buffering=0)

    def poll(self) -> int | None:
        if self.returncode is None and self._exit_at is not None and self._clock() >= self._exit_at:
            self.returncode = self._exit_code
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        code = self.poll()
        if code is None:
            raise subprocess.TimeoutExpired(cmd="claude-fake", timeout=timeout or 0.0)
        return code


class _FakeAdapter:
    def __init__(self, *, spawn_exc: Exception | None = None, claim_exc: Exception | None = None) -> None:
        self.spawn_exc = spawn_exc
        self.claim_exc = claim_exc
        self.alive = True
        self.dispose_calls = 0

    def spawn_warm(self, profile: ProfileKey, *, timeout_s: float = 30.0) -> object:
        if self.spawn_exc is not None:
            raise self.spawn_exc
        return {"profile": profile, "timeout_s": timeout_s}

    def is_alive(self, handle: object) -> bool:
        return self.alive

    def claim(self, handle: object) -> object:
        if self.claim_exc is not None:
            raise self.claim_exc
        return handle

    def dispose(self, handle: object) -> None:
        self.dispose_calls += 1

    def rss_mb(self, handle: object) -> float:
        return 10.0


def _patch_os_hooks(monkeypatch: pytest.MonkeyPatch, factory: Callable[[], _FakePopen]) -> None:
    monkeypatch.setattr(adapter_mod, "spawn_registered", lambda *a, **kw: factory())
    monkeypatch.setattr(adapter_mod, "register_child", lambda *a, **kw: None)
    monkeypatch.setattr(adapter_mod, "unregister_child", lambda *a, **kw: None)
    monkeypatch.setattr(adapter_mod, "terminate_process_group", lambda *a, **kw: True)
    monkeypatch.setattr(adapter_mod, "get_process_start_time", lambda pid: "1000")
    monkeypatch.setattr(adapter_mod, "get_pgid_rss_bytes", lambda pgid: 1024 * 1024)
    monkeypatch.setattr(adapter_mod, "_pgid_of", lambda proc: proc.pid)


def test_standby_event_counters_are_separate_and_deterministic() -> None:
    ev = _events_mod()
    counters = ev.StandbyEventCounters()
    assert counters.snapshot() == {"spawn_failed": 0, "claim_dead": 0, "cold_fallback": 0}

    counters.record(ev.StandbyEventKind.SPAWN_FAILED)
    counters.record(ev.StandbyEventKind.CLAIM_DEAD)
    counters.record(ev.StandbyEventKind.CLAIM_DEAD)
    counters.record(ev.StandbyEventKind.COLD_FALLBACK)
    assert counters.snapshot() == {"spawn_failed": 1, "claim_dead": 2, "cold_fallback": 1}

    with pytest.raises(ValueError):
        counters.record("unknown_event")


def test_pool_records_spawn_failed_and_claim_dead_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = _events_mod()
    monkeypatch.setattr(pool_mod.fsm, "parse_limits", lambda *a: replace(StandbyLimits(), enabled=True))
    profile = _test_profile()

    fail_pool = pool_mod.DemandStandbyPool({adapter_mod.BACKEND_ID: _FakeAdapter(spawn_exc=RuntimeError("boom"))}, max_workers=1)
    try:
        fail_pool.submit_demand(profile)
        _wait_pool_idle(fail_pool)
        snap_fail = fail_pool.snapshot()
        assert snap_fail["spawn_failed"] == 1
        assert snap_fail["claim_dead"] == 0
    finally:
        fail_pool.drain_and_shutdown(timeout_s=2.0)

    dead_adapter = _FakeAdapter(claim_exc=RuntimeError("claude_standby_dead"))
    dead_pool = pool_mod.DemandStandbyPool({adapter_mod.BACKEND_ID: dead_adapter}, max_workers=1)
    try:
        dead_pool.submit_demand(profile)
        _wait_pool_idle(dead_pool)
        dead_adapter.alive = False
        assert dead_pool.claim(profile) is None
        _wait_pool_idle(dead_pool)
        snap_dead = dead_pool.snapshot()
        assert snap_dead["claim_dead"] == 1
        assert snap_dead["spawn_failed"] == 0
    finally:
        dead_pool.drain_and_shutdown(timeout_s=2.0)


def test_acquire_claude_run_proc_records_cold_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    ev = _events_mod()
    counters = ev.get_standby_events()
    counters.reset()

    class _MissPool:
        def claim(self, profile: ProfileKey) -> None:
            return None

    cold_proc = _FakePopen(_FakeClock(), exit_at=None, exit_code=0)
    try:
        monkeypatch.setattr(adapter_mod, "_limits_enabled", lambda: True)
        monkeypatch.setattr(adapter_mod, "_get_pool", lambda: _MissPool())
        req = adapter_mod.ClaudeRunRequest(model="test-model", effort="medium", env_digest="digest-01")
        proc, warm, _release = adapter_mod.acquire_claude_run_proc(req, lambda: cold_proc)
        assert proc is cold_proc
        assert warm is False
        assert counters.snapshot()["cold_fallback"] == 1
    finally:
        cold_proc.stderr.close()


def test_synthetic_delayed_exit_diagnostics_and_release_claimed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ev = _events_mod()
    ev.get_standby_events().reset()
    monkeypatch.setattr(pool_mod.fsm, "parse_limits", lambda *a: replace(StandbyLimits(), enabled=True))
    clock = _FakeClock(0.0)
    secret_token = "sk-ant-api03-DELAYED999"
    secret_prompt = "confidential-prompt-xyz"
    proc = _FakePopen(
        clock,
        exit_at=0.5,
        exit_code=1,
        stderr_bytes=f"fatal ANTHROPIC_API_KEY={secret_token} prompt={secret_prompt}\n".encode("utf-8"),
    )
    _patch_os_hooks(monkeypatch, lambda: proc)
    adapter = adapter_mod.ClaudeStandbyAdapter(argv_factory=lambda p: ["claude-fake"], base_env_provider=dict, driver=_FakeDriver())
    pool = pool_mod.DemandStandbyPool({adapter_mod.BACKEND_ID: adapter}, clock=clock, max_workers=1)
    try:
        pool.submit_demand(_test_profile())
        _wait_pool_idle(pool)
        claimed = pool.claim(_test_profile())
        assert claimed is not None
        assert pool.snapshot()["claimed"] == 1

        clock.advance(0.6)
        with caplog.at_level(logging.DEBUG, logger="core.stdio_resident"):
            pool.release_claimed(claimed.slot_id, success=False)
        _wait_pool_idle(pool)

        snap = pool.snapshot()
        assert snap["claimed"] == 0
        assert snap["ready"] == 0
        assert snap["disposes"] == 1
        assert secret_token not in caplog.text
        assert secret_prompt not in caplog.text
        for record in ev.get_standby_events().recent_diagnostics():
            assert "raw_tail" not in record
            assert secret_token not in repr(record)
            assert secret_prompt not in repr(record)
    finally:
        pool.drain_and_shutdown(timeout_s=2.0)
        if not proc.stderr.closed:
            proc.stderr.close()


def test_default_settle_s_unchanged_and_no_auto_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    sig = inspect.signature(adapter_mod.ClaudeStandbyAdapter.__init__)
    assert sig.parameters["settle_s"].default == pytest.approx(0.2)

    clock = _FakeClock(0.0)
    spawn_calls = 0

    def _make_dead() -> _FakePopen:
        nonlocal spawn_calls
        spawn_calls += 1
        return _FakePopen(clock, exit_at=0.0, exit_code=1)

    _patch_os_hooks(monkeypatch, _make_dead)
    adapter = adapter_mod.ClaudeStandbyAdapter(argv_factory=lambda p: ["claude-fake"], base_env_provider=dict, driver=_FakeDriver())
    with pytest.raises(RuntimeError, match="claude_standby_spawn_failed"):
        _ = adapter.spawn_warm(_test_profile())
    assert spawn_calls == 1

    claim_calls = 0
    cold_calls = 0
    cold_proc = _FakePopen(clock, exit_at=None, exit_code=0)

    class _SingleClaimPool:
        def claim(self, profile: ProfileKey) -> None:
            nonlocal claim_calls
            claim_calls += 1
            return None

    def _spawn_cold() -> _FakePopen:
        nonlocal cold_calls
        cold_calls += 1
        return cold_proc

    try:
        monkeypatch.setattr(adapter_mod, "_limits_enabled", lambda: True)
        monkeypatch.setattr(adapter_mod, "_get_pool", lambda: _SingleClaimPool())
        req = adapter_mod.ClaudeRunRequest(model="test-model", effort="medium", env_digest="digest-01")
        _ = adapter_mod.acquire_claude_run_proc(req, _spawn_cold)
        assert claim_calls == 1
        assert cold_calls == 1
    finally:
        cold_proc.stderr.close()
