from __future__ import annotations

import importlib
import types

import pytest

from core import continuity_claim_policy as policy
from core import continuity_index_adapter as adapter


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "AGY_HONEST_TERMINATION_V2",
        "AGY_CONTINUITY_TWO_PHASE",
        "AGY_CONTINUITY_RETRY_GRACE_S",
        "AGY_CONTINUITY_MAX_PENDING",
    ):
        monkeypatch.delenv(name, raising=False)


def _require(module_name, attr=None):
    module = importlib.import_module(module_name)
    if attr is not None:
        getattr(module, attr)
    return module


def _fresh_index():
    return adapter.ContinuityIndexAdapter()


class _FakeToolTurn:
    calls = ()
    error = None
    ok = False

    ok = False
    error = None

    def finish(self):
        pass


class _FakeStream:
    resilience = False

    def __init__(self, emitted):
        self.emitted = emitted
        self.disconnected = False
        self.ctx = {"defer_explicit_finalize": None, "stream_committed": False}
        self.tool_turn = _FakeToolTurn()
        self.handler = types.SimpleNamespace(
            _error_body=lambda out, resilience: None,
            close_connection=False,
        )

    def emit(self, payload):
        self.emitted.append(str(payload))
        return True

    def error_chunk(self, payload, usage):
        return "error:" + str(payload)


class _FakeRunner:
    def __init__(self, emitted):
        self.s = _FakeStream(emitted)
        self.delivery_fsm = types.SimpleNamespace(wire_committed=True)

    def cancelled(self):
        return False

    def error_usage(self, out):
        return None


def test_honest_flag_defaults_to_legacy():
    assert adapter.honest_termination_v2_enabled() is False


def test_honest_flag_opt_in(monkeypatch):
    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    assert adapter.honest_termination_v2_enabled() is True


def test_continuity_flag_defaults_to_legacy():
    assert adapter.continuity_two_phase_enabled() is False


def test_continuity_config_reads_env(monkeypatch):
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "true")
    monkeypatch.setenv("AGY_CONTINUITY_RETRY_GRACE_S", "10")
    monkeypatch.setenv("AGY_CONTINUITY_MAX_PENDING", "64")
    config = adapter.continuity_config_from_env()
    assert config.enabled is True
    assert config.retry_grace_s == 10.0
    assert config.max_pending_claims == 64


def test_disabled_adapter_performs_zero_writes():
    index = _fresh_index()
    decision = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 0.0, "c1")
    assert decision.action is policy.ClaimAction.CLAIM_NEW
    assert index.record_count() == 0
    assert index.commit("t1", 1.0) is None
    index.clear()
    assert index.record_count() == 0


def test_identical_retry_within_grace_reuses_chain(monkeypatch):
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "1")
    index = _fresh_index()
    first = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 100.0, "c1")
    assert first.action is policy.ClaimAction.CLAIM_NEW
    assert index.record_count() == 1
    second = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 120.0, "c2")
    assert second.action is policy.ClaimAction.IDEMPOTENT_REUSE
    assert second.chain_id == "c1"
    assert second.is_self_tombstone is False
    assert index.record_count() == 1


def test_distinct_fingerprint_fork_isolates(monkeypatch):
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "1")
    index = _fresh_index()
    first = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 100.0, "c1")
    assert first.action is policy.ClaimAction.CLAIM_NEW
    fork = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f2", 1), 101.0, "c2")
    assert fork.action is policy.ClaimAction.FORK_ISOLATE
    assert fork.chain_id == "c2"
    assert index.record_count() == 2
    committed = index.commit("t1", 102.0)
    assert committed is not None
    assert committed.phase == "committed"


def test_rollback_kill_switch_leaves_legacy_reader_intact(monkeypatch):
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "1")
    index = _fresh_index()
    first = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 100.0, "c1")
    assert first.action is policy.ClaimAction.CLAIM_NEW
    assert index.record_count() == 1
    monkeypatch.setenv("AGY_CONTINUITY_TWO_PHASE", "0")
    legacy = index.claim_or_reuse(policy.ClaimKey("t1", "r1", "f1", 1), 101.0, "c2")
    assert legacy.action is policy.ClaimAction.CLAIM_NEW
    assert legacy.chain_id == "c2"
    assert index.record_count() == 1
    assert index.commit("t1", 102.0) is None
    index.clear()
    assert index.record_count() == 1


def test_turn_finalization_rc1_partial_text_is_error(monkeypatch):
    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    tf = _require("core.turn_finalization", "_legacy_done")
    _require("core.stream_termination_fsm", "step_stream_termination")
    calls = []

    def fake_state(state, rc, message=None):
        calls.append((state, rc, message))
        return state, rc, message

    request = types.SimpleNamespace(payload=[1, "x", {}], result_ev=None)
    ports = types.SimpleNamespace(state=fake_state, is_client_gone=lambda: False)
    result = types.SimpleNamespace(rc=1, result_status="ERROR")
    snapshot = types.SimpleNamespace(
        result=result, delivery=types.SimpleNamespace(pieces_empty=True)
    )
    resolution = types.SimpleNamespace(final=False)
    runtime = types.SimpleNamespace(stderr=lambda: "")
    tf._legacy_done(request, ports, snapshot, resolution, runtime)
    assert calls and calls[-1][0] == "error"


def test_sse_committed_not_proceed_emits_error_and_done(monkeypatch):
    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    sse = _require("agy_runtime.sse_body_runner", "_SseBodyRunner")
    emitted = []
    runner = _FakeRunner(emitted)
    sse._SseBodyRunner.finish(runner, {})
    assert len(emitted) == 1
    assert emitted[0].startswith("event: error\ndata: ")
    assert '"error"' in emitted[0]
    assert emitted[0].endswith("data: [DONE]\n\n")


def test_silent_stdout_uses_sqlite_progress_until_it_stops(monkeypatch):
    import threading
    import time
    from pathlib import Path

    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    stream = _require("agy_runtime.lossless_streaming_delivery", "_stream_under_watchdog")
    stopped, advancing = threading.Event(), threading.Event()
    advancing.set()
    progress, logs = [0.0], []

    def probe():
        if advancing.is_set():
            progress[0] = time.monotonic()
        return progress[0]

    def blocked_stdout(_run):
        assert stopped.wait(2.0)
        return iter(())

    state = types.SimpleNamespace(transition=lambda _event: (True, None), snapshot=lambda: None)
    monkeypatch.setattr(stream, "_FinalTurnState", lambda *_: state)
    monkeypatch.setattr(stream, "_io_error", lambda _snap, reason: reason)
    monkeypatch.setattr(stream, "_teardown", lambda *_: stopped.set())
    ctx = types.SimpleNamespace(
        options=types.SimpleNamespace(sqlite_progress_probe=probe, log_fn=logs.append),
        limits=types.SimpleNamespace(final_turn_idle_timeout_s=0.08), guard=object(),
    )
    worker = threading.Thread(target=lambda: list(stream._stream_under_watchdog(
        types.SimpleNamespace(req_id="sqlite-progress"), blocked_stdout, ctx, None,
    )))
    worker.start()
    try:
        assert not stopped.wait(0.3)
        advancing.clear()
        assert stopped.wait(1.0)
    finally:
        stopped.set()
        worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert any("final_turn_idle_timeout" in entry for entry in logs)


def test_raising_sqlite_probe_is_failure_isolated(monkeypatch):
    import threading
    from pathlib import Path

    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    stream = _require("agy_runtime.lossless_streaming_delivery", "_stream_under_watchdog")
    stopped, calls = threading.Event(), []

    def probe():
        calls.append(True)
        raise RuntimeError("SQLite temporarily unavailable")

    def blocked_stdout(_run):
        assert stopped.wait(1.0)
        return iter(())

    state = types.SimpleNamespace(transition=lambda _event: (True, None), snapshot=lambda: None)
    monkeypatch.setattr(stream, "_FinalTurnState", lambda *_: state)
    monkeypatch.setattr(stream, "_io_error", lambda _snap, reason: reason)
    monkeypatch.setattr(stream, "_teardown", lambda *_: stopped.set())
    ctx = types.SimpleNamespace(
        options=types.SimpleNamespace(sqlite_progress_probe=probe, log_fn=lambda _: None),
        limits=types.SimpleNamespace(final_turn_idle_timeout_s=0.08), guard=object(),
    )
    assert list(stream._stream_under_watchdog(
        types.SimpleNamespace(req_id="sqlite-error"), blocked_stdout, ctx, None,
    )) == []
    assert calls and stopped.is_set()


def test_blocking_liveness_probe_does_not_stall_watchdog_or_hard_cap(monkeypatch):
    import threading
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    sync = _require("agy_runtime.lossless_delivery_sync", "FinalTurnIdleWatchdog")
    block, completed = threading.Event(), threading.Event()
    fired = []

    def on_timeout(waited):
        fired.append(waited)
        completed.set()

    wd = sync.FinalTurnIdleWatchdog(
        idle_timeout_s=0.05, max_total_s=0.12,
        on_timeout=on_timeout, liveness_probe=lambda: block.wait(),
    )
    try:
        wd.start()
        assert completed.wait(0.5)
        assert not block.is_set()
        wd._thread.join(timeout=0.1)
        assert not wd._thread.is_alive()
        assert len(fired) == wd.fire_count == 1
    finally:
        wd.stop()
        block.set()


def test_constant_liveness_probe_fires_after_single_idle_interval(monkeypatch):
    import threading
    import time
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    sync = _require("agy_runtime.lossless_delivery_sync", "FinalTurnIdleWatchdog")
    for value in (0.0, 1700000000.0, True):
        completed, fired = threading.Event(), []

        def on_timeout(_waited):
            fired.append(time.monotonic())
            completed.set()

        wd = sync.FinalTurnIdleWatchdog(
            idle_timeout_s=0.08, on_timeout=on_timeout,
            liveness_probe=lambda: value,
        )
        started = time.monotonic()
        try:
            wd.start()
            assert completed.wait(0.14), value
            assert len(fired) == wd.fire_count == 1
            assert fired[0] - started < 0.14, value
        finally:
            wd.stop()


def test_stop_during_inflight_probe_suppresses_on_timeout(monkeypatch):
    import threading
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    sync = _require("agy_runtime.lossless_delivery_sync", "FinalTurnIdleWatchdog")
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    fired = []

    def probe():
        entered.set()
        release.wait(2.0)
        finished.set()
        return False

    wd = sync.FinalTurnIdleWatchdog(
        idle_timeout_s=0.03, on_timeout=fired.append, liveness_probe=probe,
    )
    try:
        wd.start()
        assert entered.wait(0.5)
        wd.stop()
        release.set()
        assert finished.wait(0.5)
        wd._thread.join(timeout=0.1)
        assert not wd._thread.is_alive()
        assert fired == []
        assert wd.fire_count == 0
    finally:
        release.set()
        wd.stop()


def test_process_wide_probe_cap_bounds_threads_across_watchdogs(monkeypatch):
    import threading
    import time
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bridges/agy-bridge"))
    sync_mod = _require("agy_runtime.lossless_delivery_sync", "FinalTurnIdleWatchdog")
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(sync_mod, "_PROBE_SLOTS", slots)
    block = threading.Event()
    entered, exited, fired = [], [], []
    lock = threading.Lock()
    completed = threading.Event()
    barrier = threading.Barrier(7)

    def probe():
        with lock:
            entered.append(1)
        block.wait(2.0)
        with lock:
            exited.append(1)
        return 1.0

    def record_timeout(index):
        with lock:
            fired.append(index)
            if len(fired) == 6:
                completed.set()

    watchdogs = [
        sync_mod.FinalTurnIdleWatchdog(
            idle_timeout_s=0.04, max_total_s=0.09,
            on_timeout=lambda *args, index=index: record_timeout(index),
            liveness_probe=probe,
        )
        for index in range(6)
    ]

    def start_watchdog(watchdog):
        barrier.wait(timeout=0.5)
        watchdog.start()

    starters = [threading.Thread(target=start_watchdog, args=(wd,)) for wd in watchdogs]
    try:
        for starter in starters:
            starter.start()
        started = time.monotonic()
        barrier.wait(timeout=0.5)
        assert completed.wait(max(0.0, 0.8 - (time.monotonic() - started)))
        assert time.monotonic() - started < 0.8
        assert not block.is_set()
        for starter in starters:
            starter.join(timeout=0.2)
            assert not starter.is_alive()
        for wd in watchdogs:
            wd.stop()
        with lock:
            assert sorted(fired) == list(range(6))
            assert 0 < len(entered) <= 2
        assert all(wd.fire_count == 1 for wd in watchdogs)
    finally:
        block.set()
        for starter in starters:
            if starter.ident is not None:
                starter.join(timeout=0.5)
        for wd in watchdogs:
            wd.stop()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            with lock:
                finished = len(exited) == len(entered)
            if finished:
                break
            time.sleep(0.001)
        with lock:
            assert len(exited) == len(entered)
        # Joining collectors ensures their finally blocks have released the slots.
        acquired = []
        try:
            for _ in range(2):
                remaining = max(0.0, deadline - time.monotonic())
                assert slots.acquire(timeout=remaining)
                acquired.append(True)
            for _ in acquired:
                slots.release()
            acquired.clear()
            for _ in range(2):
                assert slots.acquire(blocking=False)
                acquired.append(True)
        finally:
            for _ in acquired:
                slots.release()


def test_sqlite_progress_probe_composite_liveness(monkeypatch):
    monkeypatch.setenv("AGY_HONEST_TERMINATION_V2", "1")
    fsm = _require("core.stream_termination_fsm", "is_stream_alive")
    config = fsm.TerminationPolicyConfig(enabled=True, sqlite_progress_grace_s=60.0)
    alive, source = fsm.is_stream_alive(1000.0, 800.0, 990.0, config)
    assert alive is True
    assert source == "sqlite_progress_active"
    dead, dead_source = fsm.is_stream_alive(1000.0, 800.0, 800.0, config)
    assert dead is False
    assert dead_source == "idle_timeout"
