"""Ограниченный параллельный shutdown потомков хаба (`AbandonProcessGroup=true`, `<= 12.0 с`, 0 сирот)."""

from __future__ import annotations

import glob
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import core.hub_shutdown_hooks as hooks
from core.backend_adapter import AdapterRegistry
from core.child_registry import STATE_DIR_ENV, own_registered_pgids, register_child
from core.stdio_resident import claude_standby_adapter as claude_mod
from core.stdio_resident import codex_standby_adapter as codex_mod
from core.stdio_resident.demand_standby_pool import DemandStandbyPool
from core.stdio_resident.process_io import ResidentProcessHandle
from core.stdio_resident.process_reaper import get_process_start_time, terminate_entries
from core.stdio_resident.standby_pool_fsm import ProfileKey

SHUTDOWN_BUDGET_S = 12.0  # < BRIDGE_SHUTDOWN_GRACE_S=15 < BRIDGE_DRAIN_TAIL_S=20
SLOTS = 8
GRACE_S = 2.0
_SIGTERM_PROOF_SLEEPER = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"  # эскалация до SIGKILL обязательна
    "print('ready', flush=True)\n"
    "time.sleep(300)\n"
)


def _zc_dirs(base: Path) -> set[str]:
    """`zc-*` каталоги ТОЛЬКО внутри изолированного `base` (глобальный TMPDIR небезопасен при xdist/живых сессиях)."""
    return set(glob.glob(str(base / "zc-codex-*"))) | set(glob.glob(str(base / "zc-claude-*")))


def _assert_all_dead(pgids: list[int]) -> None:
    for pgid in pgids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)


class _ZcCodexDriver:
    """Минимальный драйвер: `zc-codex-*` HOME без реального codex-handshake."""

    def build_zero_canon_env(self, env: dict[str, str], root: str) -> dict[str, str]:
        os.mkdir(os.path.join(root, "cwd"), 0o700)
        return dict(env)

    def run_handshake(self, _proc: Any, timeout_s: float = 30.0) -> bool:
        _ = timeout_s
        return True


class _Recording:
    """Запоминает PGID спавнов адаптера."""

    def __init__(self, inner: Any, pgid_of: Any) -> None:
        self.inner, self.pgids, self.workers, self._pgid_of = inner, [], [], pgid_of

    def spawn_warm(self, profile: ProfileKey, *, timeout_s: float) -> Any:
        handle = self.inner.spawn_warm(profile, timeout_s=timeout_s)
        self.pgids.append(self._pgid_of(handle))
        self.workers.append(handle)
        return handle

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _pool(adapter: Any, backend: str) -> DemandStandbyPool:
    dyn = {"enabled": True, "global_max_slots": 2, "max_slots_per_profile": 1, "warmup_timeout_s": 20.0}
    return DemandStandbyPool({backend: adapter}, config_provider=lambda: ({}, dyn), max_workers=4)


def _wait_ready(pools: list[DemandStandbyPool], want: int) -> None:
    deadline = time.monotonic() + 30.0
    while sum(int(p.snapshot()["ready"]) for p in pools) < want:  # type: ignore[call-overload]
        assert time.monotonic() < deadline, [p.snapshot() for p in pools]
        time.sleep(0.05)


def test_hub_shutdown_8_resident_plus_4_standby_within_budget_zero_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zc_root = tmp_path / "zc-tmp"  # изолированный TMPDIR: все zc-* создаются здесь, глобальный /tmp не трогаем
    zc_root.mkdir()
    monkeypatch.setenv("TMPDIR", str(zc_root))
    monkeypatch.setattr(tempfile, "tempdir", str(zc_root))
    argv = [sys.executable, "-c", _SIGTERM_PROOF_SLEEPER]
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    handles: list[ResidentProcessHandle] = []
    pools: list[DemandStandbyPool] = []
    codex_pgids: list[int] = []
    claude_pgids: list[int] = []
    try:

        # N=8 резидентных слотов, игнорирующих SIGTERM (start_new_session=True внутри spawn).
        for _ in range(SLOTS):
            handles.append(ResidentProcessHandle.spawn(argv, str(tmp_path), env))
        for handle in handles:
            assert handle.read_line(timeout_s=10.0) is not None  # хэндлер SIGTERM уже установлен
        entries = [SimpleNamespace(slot_id=f"s{i}", handle=h) for i, h in enumerate(handles)]

        # 2 Codex + 2 Claude warm-слота (zero-canon: zc-* HOME), каждый игнорирует SIGTERM.
        codex = _Recording(
            codex_mod.CodexStandbyAdapter(
                argv_factory=lambda _p: argv, base_env_provider=lambda: env, driver_factory=_ZcCodexDriver  # type: ignore[arg-type]
            ),
            lambda w: w.pgid or w.handle.pid,
        )
        claude = _Recording(
            claude_mod.ClaudeStandbyAdapter(argv_factory=lambda _p: argv, base_env_provider=lambda: env, settle_s=0.1),
            lambda w: w.pgid,
        )
        codex_pool, claude_pool = _pool(codex, "codex"), _pool(claude, claude_mod.BACKEND_ID)
        pools.extend([codex_pool, claude_pool])
        codex_pgids, claude_pgids = codex.pgids, claude.pgids  # живые списки для finally
        profiles = [
            (codex_pool, ProfileKey("codex", "m", "low", "zero-canon", f"cx{i}", "zc-static")) for i in range(2)
        ] + [(claude_pool, ProfileKey(claude_mod.BACKEND_ID, "m", "low", "zero-canon", f"cl{i}", "workspace")) for i in range(2)]
        for pool, profile in profiles:
            pool.submit_demand(profile)
        _wait_ready([codex_pool, claude_pool], 4)
        assert len(codex.pgids) == 2 and len(claude.pgids) == 2
        assert len(_zc_dirs(zc_root)) == 4
        for worker in codex.workers:  # `ready` печатается ПОСЛЕ SIG_IGN: shutdown не гонится со стартом интерпретатора
            assert worker.handle.read_line(timeout_s=10.0) is not None
        for worker in claude.workers:
            assert select.select([worker.proc.stdout], [], [], 10.0)[0] and worker.proc.stdout.readline().strip() == b"ready"

        monkeypatch.setattr(codex_mod, "_pool", codex_pool)
        monkeypatch.setattr(claude_mod, "_pool", claude_pool)
        monkeypatch.setattr(hooks, "child_process_groups", lambda: [])  # только первичный (не страховочный) путь
        swept: list[bool] = []

        class _Backends:
            def shutdown(self, exclude: tuple[str, ...] = ()) -> None:
                assert exclude == ("droid",)
                terminate_entries(entries, lambda e, g: e.handle.terminate_gracefully(g), GRACE_S, "test", SimpleNamespace(exception=lambda *a: None))

        started = time.monotonic()
        hooks.shutdown_hub_children(
            _Backends(), lambda: 0, SimpleNamespace(kill_all_active=lambda: None), lambda: swept.append(True)
        )
        elapsed = time.monotonic() - started

        pgids = [h.pid for h in handles] + codex.pgids + claude.pgids
        assert len(set(pgids)) == 12
        _assert_all_dead(pgids)
        assert _zc_dirs(zc_root) == set()
        assert swept == [True]
        # Последовательно было бы >= SLOTS * GRACE_S + 4 * GRACE_S = 24 с; параллельно — O(1) от числа слотов.
        assert elapsed <= SHUTDOWN_BUDGET_S, elapsed
        assert elapsed < SLOTS * GRACE_S, elapsed
    finally:  # любой ранний сбой не оставляет 12 PGID и zc-* каталоги
        import signal

        for pgid in [h.pid for h in handles] + codex_pgids + claude_pgids:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for pool in pools:
            try:
                pool.drain_and_shutdown()
            except Exception:  # noqa: BLE001
                pass
        for leftover in _zc_dirs(zc_root):
            shutil.rmtree(leftover, ignore_errors=True)


def test_terminate_entries_is_parallel_and_keeps_error_contract() -> None:
    active: list[int] = []
    peak = [0]

    def _term(entry: Any, grace: float) -> None:
        active.append(1)
        peak[0] = max(peak[0], len(active))
        time.sleep(0.3)
        active.pop()
        assert 0.0 <= grace <= 5.0
        if entry.slot_id == "bad":
            raise RuntimeError("boom")

    entries = [SimpleNamespace(slot_id=f"s{i}", handle=SimpleNamespace(_pgid_dead=True)) for i in range(6)]
    entries.append(SimpleNamespace(slot_id="bad", handle=SimpleNamespace(_pgid_dead=True)))
    logged: list[str] = []
    started = time.monotonic()
    err, failed = terminate_entries(entries, _term, 5.0, "t", SimpleNamespace(exception=lambda *a: logged.append(a[-1])))
    assert time.monotonic() - started < 1.5  # 7 * 0.3 = 2.1 с при последовательном прогоне
    assert peak[0] > 1
    assert isinstance(err, RuntimeError) and [e.slot_id for e in failed] == ["bad"] and logged == ["bad"]


def test_adapter_registry_shutdown_runs_adapters_in_parallel_and_survives_failures() -> None:
    calls: list[str] = []

    def _adapter(aid: str, fail: bool = False) -> Any:
        def _shutdown() -> None:
            time.sleep(0.5)
            calls.append(aid)
            if fail:
                raise RuntimeError(aid)

        return SimpleNamespace(id=aid, shutdown=_shutdown)

    registry = object.__new__(AdapterRegistry)
    registry._adapters = {a: _adapter(a, fail=(a == "b")) for a in ("a", "b", "c", "droid")}  # type: ignore[attr-defined]
    started = time.monotonic()
    registry.shutdown(exclude=("droid",))
    assert time.monotonic() - started < 1.2  # 3 * 0.5 = 1.5 с при последовательном прогоне
    assert sorted(calls) == ["a", "b", "c"]


def test_safety_net_kills_unregistered_direct_child_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(hooks.SAFETY_TERM_ENV, "0.5")
    monkeypatch.setenv(hooks.SAFETY_KILL_ENV, "2.0")
    proc = subprocess.Popen([sys.executable, "-c", _SIGTERM_PROOF_SLEEPER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == b"ready"
        hooks.shutdown_hub_children(
            SimpleNamespace(shutdown=lambda exclude=(): None), lambda: 0, SimpleNamespace(kill_all_active=lambda: None), lambda: None
        )
        assert proc.wait(timeout=10.0) == -9  # SIGTERM проигнорирован -> страховочный SIGKILL группы
        _assert_all_dead([proc.pid])
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_safety_net_kills_pgid_registered_only_in_children_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(STATE_DIR_ENV, str(tmp_path))  # RW-001: потомок лишь в `children.json` гасится по PGID
    monkeypatch.setattr(hooks, "child_process_groups", lambda: [])
    proc = subprocess.Popen([sys.executable, "-c", _SIGTERM_PROOF_SLEEPER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == b"ready"
        start = get_process_start_time(proc.pid)
        assert start  # реальный `lstart` потомка: идентичность доказывается, а не предполагается
        register_child(proc.pid, proc.pid, "muse", start)
        assert own_registered_pgids() == {proc.pid}
        hooks.shutdown_hub_children(SimpleNamespace(shutdown=lambda exclude=(): None), lambda: 0, SimpleNamespace(kill_all_active=lambda: None), lambda: None)
        assert proc.wait(timeout=10.0) == -9
        _assert_all_dead([proc.pid])
    finally:
        proc.kill()


def test_safety_net_ignores_registry_entry_with_mismatched_start_pid_reuse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """PID reuse: запись нашего хаба с живыми `pid`/`pgid`, но чужим `start` — не наш потомок, группу не трогаем."""
    monkeypatch.setenv(STATE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(hooks, "child_process_groups", lambda: [])
    monkeypatch.setenv(hooks.SAFETY_TERM_ENV, "0.5")
    monkeypatch.setenv(hooks.SAFETY_KILL_ENV, "0.5")
    proc = subprocess.Popen([sys.executable, "-c", _SIGTERM_PROOF_SLEEPER], stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == b"ready"
        register_child(proc.pid, proc.pid, "muse", "Mon Jan  1 00:00:00 2001")  # устаревший start прежнего владельца PID
        assert own_registered_pgids() == set()
        hooks.shutdown_hub_children(SimpleNamespace(shutdown=lambda exclude=(): None), lambda: 0, SimpleNamespace(kill_all_active=lambda: None), lambda: None)
        time.sleep(1.0)
        assert proc.poll() is None  # посторонний живой процесс не сигналился
    finally:
        proc.kill()
        proc.wait()


def test_codex_and_claude_shutdown_helpers_are_noop_without_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_mod, "_pool", None)
    monkeypatch.setattr(claude_mod, "_pool", None)
    assert codex_mod.shutdown_codex_standby_pool() == 0
    assert claude_mod.shutdown_claude_standby_pool() == 0


def test_step_failures_do_not_block_other_shutdown_steps() -> None:
    order: list[str] = []

    def _boom() -> None:
        order.append("boom")
        raise RuntimeError("x")

    hooks.shutdown_hub_children(
        SimpleNamespace(shutdown=lambda exclude=(): order.append("backends")),
        _boom,
        SimpleNamespace(kill_all_active=lambda: order.append("turns")),
        lambda: order.append("sweep"),
    )
    assert {"boom", "backends", "turns", "sweep"} <= set(order) and order[-1] == "sweep"


def test_hung_sweep_cannot_push_shutdown_past_grace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """F-010: зависший `sweep_fn` ограничен общим `BRIDGE_SHUTDOWN_GRACE_S` (join с остатком бюджета)."""
    monkeypatch.setenv(STATE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(hooks, "child_process_groups", lambda: [])
    monkeypatch.setenv(hooks.GRACE_ENV, "1.5")
    started = time.monotonic()
    hooks.shutdown_hub_children(
        SimpleNamespace(shutdown=lambda exclude=(): None), lambda: 0, SimpleNamespace(kill_all_active=lambda: None),
        lambda: time.sleep(30),
    )
    assert time.monotonic() - started <= 2.5


def test_sweep_skipped_without_budget_or_when_finalizing(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[int] = []
    hooks._bounded_sweep(lambda: called.append(1), 0.0)
    monkeypatch.setattr(hooks.sys, "is_finalizing", lambda: True)
    hooks._bounded_sweep(lambda: called.append(2), 5.0)
    assert called == []
    monkeypatch.setattr(hooks.sys, "is_finalizing", lambda: False)
    hooks._bounded_sweep(lambda: called.append(3), 5.0)
    assert called == [3]


def test_resolve_shutdown_budgets_reserves_sweep_inside_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (hooks.BUDGET_ENV, hooks.SAFETY_TERM_ENV, hooks.SAFETY_KILL_ENV, hooks.SWEEP_ENV, hooks.GRACE_ENV):
        monkeypatch.delenv(name, raising=False)
    budget, term, kill, sweep = hooks.resolve_shutdown_budgets()
    assert (budget, term, kill, sweep) == (11.0, 1.0, 1.0, 1.0) and budget + term + kill + sweep < 15.0
    monkeypatch.setenv(hooks.BUDGET_ENV, "100")
    parts = hooks.resolve_shutdown_budgets()
    assert sum(parts) == pytest.approx(15.0) and all(p > 0 for p in parts)
    monkeypatch.setenv(hooks.GRACE_ENV, "3")
    assert sum(hooks.resolve_shutdown_budgets()) == pytest.approx(3.0)


def test_map_parallel_falls_back_to_sequential_when_interpreter_is_finalizing(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident import parallel_reap

    monkeypatch.setattr(parallel_reap.sys, "is_finalizing", lambda: True)
    disposed: list[int] = []
    assert parallel_reap.map_parallel(lambda i: disposed.append(i) or i, range(5)) == [0, 1, 2, 3, 4]
    assert disposed == [0, 1, 2, 3, 4]


def test_map_parallel_single_item_is_bounded_and_uses_daemon_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-002 Cycle 2: одиночный элемент тоже ограничен `timeout_s` и идёт в daemon-потоке без `_threads_queues`."""
    from core.stdio_resident import parallel_reap

    started_daemons: list[bool] = []
    real_start = threading.Thread.start

    def _track_start(self: threading.Thread) -> None:
        started_daemons.append(self.daemon)
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _track_start)
    started = time.monotonic()
    assert parallel_reap.map_parallel(lambda _: time.sleep(30), [1], timeout_s=0.3) == [None]
    assert time.monotonic() - started <= 1.2
    assert started_daemons == [True]


def test_map_parallel_is_bounded_against_hung_workers() -> None:
    """F-002: зависший воркер не блокирует выход; позиции зависших дают `None`."""
    from core.stdio_resident import parallel_reap

    started = time.monotonic()
    assert parallel_reap.map_parallel(lambda _: time.sleep(30), [1, 2], timeout_s=0.3) == [None, None]
    assert time.monotonic() - started <= 1.2


def test_map_parallel_survives_thread_start_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.stdio_resident import parallel_reap

    real_start, calls = threading.Thread.start, [0]

    def _start(self: threading.Thread) -> None:
        calls[0] += 1
        if calls[0] > 2:  # 2 первых воркера ушли, дальше отказ создания потока
            raise RuntimeError("can't create new thread at interpreter shutdown")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _start)
    disposed: list[int] = []

    def _dispose(i: int) -> int:
        disposed.append(i)
        if i == 3:
            raise ValueError("boom")
        return i

    assert parallel_reap.map_parallel(_dispose, range(6), quiet=True) == [0, 1, 2, None, 4, 5]
    assert sorted(disposed) == [0, 1, 2, 3, 4, 5]  # каждый элемент погашен ровно один раз


def test_terminate_entries_passes_sigkill_budget_and_treats_timeout_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-001 Cycle 2: timeout_s >= grace_s + _SIGKILL_DEADLINE_S, а `None` по таймауту считается сбоем."""
    from core.stdio_resident import process_reaper

    seen_timeouts: list[float | None] = []

    def _fake_map(fn: Any, items: Any, *, quiet: bool = False, timeout_s: float | None = None) -> list[Any]:
        seen_timeouts.append(timeout_s)
        return [None for _ in items]  # имитация таймаута `map_parallel`

    monkeypatch.setattr(process_reaper, "map_parallel", _fake_map)
    entries = [SimpleNamespace(slot_id="s-timeout", handle=SimpleNamespace())]  # без `_pgid_dead`
    err, failed = terminate_entries(entries, lambda e, g: None, 10.0, "t", SimpleNamespace(exception=lambda *a: None))
    assert seen_timeouts == [12.5] and seen_timeouts[0] > 11.0
    assert err is None and failed == entries


def test_shutdown_hub_children_survives_set_blocked_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-010 Cycle 2: сбой `spawn_registered.set_blocked` не срывает shutdown до `terminate_proc_groups_parallel`."""
    killed_called: list[bool] = []
    swept: list[bool] = []

    class _BrokenSpawn:
        pass

    monkeypatch.setattr(hooks, "spawn_registered", _BrokenSpawn())
    monkeypatch.setattr(hooks, "_safety_net_groups", lambda: [])
    monkeypatch.setattr(hooks, "terminate_proc_groups_parallel", lambda *a, **kw: killed_called.append(True))
    monkeypatch.setattr(hooks, "shutdown_codex_standby_pool", lambda: None)
    monkeypatch.setattr(hooks, "shutdown_claude_standby_pool", lambda: None)
    hooks.shutdown_hub_children(
        SimpleNamespace(shutdown=lambda **kw: None),
        lambda: None,
        SimpleNamespace(kill_all_active=lambda: None),
        lambda: swept.append(True),
    )
    assert killed_called == [True] and swept == [True]


def test_shutdown_hub_children_survives_thread_start_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-002 Cycle 3: отказ `threading.Thread.start()` не прерывает shutdown до PGID-страховки."""
    killed_called: list[bool] = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("cannot start thread")))
    monkeypatch.setattr(hooks, "_safety_net_groups", lambda: [])
    monkeypatch.setattr(hooks, "terminate_proc_groups_parallel", lambda *a, **kw: killed_called.append(True))
    monkeypatch.setattr(hooks, "shutdown_codex_standby_pool", lambda: None)
    monkeypatch.setattr(hooks, "shutdown_claude_standby_pool", lambda: None)
    hooks.shutdown_hub_children(
        SimpleNamespace(shutdown=lambda **kw: None),
        lambda: None,
        SimpleNamespace(kill_all_active=lambda: None),
        lambda: None,
    )
    assert killed_called == [True]


def test_shutdown_blocked_rejects_stdio_resident_and_warm_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-001 Cycle 3: прямой/warm spawn (`process_io`, `claude_standby`, `muse_warm`) тоже блокируется после снимка."""
    from core import proc_groups
    from core.stdio_resident.muse_warm_client import _StdioMspTransport

    spawned: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: spawned.append(a))
    proc_groups.spawn_registered.set_blocked(True)  # type: ignore[attr-defined]
    try:
        with pytest.raises(RuntimeError):
            ResidentProcessHandle.spawn(["sleep", "1"], cwd="/tmp")
        with pytest.raises(RuntimeError, match="claude_standby_spawn_failed"):
            claude_mod.ClaudeStandbyAdapter(claude_bin="claude", argv_factory=lambda _k: ["claude"]).spawn_warm(
                ProfileKey("claude-p-bridge", "claude-sonnet-5-5", "high", "", "", "workspace")
            )
        with pytest.raises(RuntimeError, match="shutting down"):
            _StdioMspTransport(["muse"], lambda *a: True, 1.0)
        assert spawned == []
    finally:
        proc_groups.spawn_registered.set_blocked(False)  # type: ignore[attr-defined]


@pytest.mark.parametrize(("raw", "expected"), [("0", 64), ("-3", 64), ("", 64), ("abc", 64), ("5", 5)])
def test_reap_workers_cap_below_one_falls_back_to_default(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    from core.stdio_resident import parallel_reap

    monkeypatch.setenv(parallel_reap.WORKERS_ENV, raw)
    assert parallel_reap.reap_workers_cap() == expected
    assert parallel_reap._DEFAULT_WORKERS == 64
