from __future__ import annotations

from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, Thread, current_thread
from time import monotonic
from typing import cast, final
from unittest.mock import Mock, patch

import pytest

from adapters import agy_join_resilience as joins
from adapters import agy_sqlite_ro as ro
from adapters.agy_cid_binding import AgyCidBinder, BindRequest, CidProvenance
from adapters.agy_reasoning_runner import RunnerConfig
from adapters.agy_turn_delivery import TurnRunner
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from core.agy_reasoning_flags import resolve_sqlite_reasoning_flag
from core.agy_reasoning_fsm import FsmEffect
from core.agy_reasoning_proto import ProtoExtractStatus
from core.backend_adapter import BackendProtocolError, TurnContext
from core.stdio_resident.runtime_types import ResidentStreamError

_CFG = RunnerConfig(join_timeout_s=0.15, final_drain_budget_s=0.01)
_ENABLED = resolve_sqlite_reasoning_flag({"SQLITE_REASONING_ENABLED": True})

@contextmanager
def _armed(
    directory: Path, sink: Callable[[tuple[FsmEffect, ...]], None] = lambda _: None
) -> Generator[tuple[TurnRunner, Mock]]:
    binder = AgyCidBinder()
    runner = TurnRunner(_CFG, sink, binder, policy_eval=lambda: _ENABLED)
    source = CidProvenance.NATIVE_CONTROL_FRAME
    request = BindRequest("turn", "c1", source, directory.resolve())
    with patch.object(binder, "release", side_effect=binder.release) as released:
        assert runner.arm(request)
        try:
            yield runner, released
        finally:
            if not runner.is_finalized:
                runner.cancel()
                runner.join_blocking()
                _ = runner.finalize_exited()

@contextmanager
def _blocked_poll(runner: TurnRunner) -> Generator[None]:
    entered, release = Event(), Event()
    def poll_once(now_s: float | None = None) -> float:
        entered.set()
        _ = release.wait(5)
        return _CFG.idle_poll_s
    with patch.object(runner, "poll_once", poll_once):
        try:
            assert runner.start()
            assert entered.wait(5)
            assert not runner.sink_in_flight
            yield
        finally:
            release.set()
        runner.join_blocking()

@final
class _Reader:
    def __init__(self, cid: str = "c1") -> None:
        self.bound_cid, self.is_finalized, self.reaps = cid, False, 0
        self.release, self.waiting, self.closed = Event(), Event(), Event()
        self.watcher: Thread | None = None
        self.finalize_gate: Event | None = None
    def is_reader_alive(self) -> bool:
        return not self.release.is_set()
    def interrupt_active_conn(self) -> None: ...
    def join_blocking(self) -> None:
        self.watcher = current_thread()
        self.waiting.set()
        _ = self.release.wait(5)
    def finalize_exited(self) -> bool:
        self.waiting.set()
        assert self.finalize_gate is None or self.finalize_gate.wait(5)
        self.is_finalized = not self.is_reader_alive()
        return self.is_finalized
    def reap(self) -> None:
        self.reaps += 1
        self.release.set()
        _ = self.finalize_exited()

def _park(reg: joins.QuarantineRegistry, cid: str) -> _Reader:
    reader = _Reader(cid)
    reg.register_late([reader], joins.DeferredHomeGuard([reader], reader.closed.set))
    assert not reg.reap_bounded(reader, wait_s=0.0, max_watchers=0)
    return reader

def test_classify_unjoined_reader_matrix() -> None:
    for busy, cancelled, expected in (
        (False, False, joins.JoinDisposition.DEFERRED_READER),
        (True, False, joins.JoinDisposition.WRITER_STALLED),
        (False, True, joins.JoinDisposition.CANCELLED),
        (True, True, joins.JoinDisposition.CANCELLED),
    ):
        got = joins.classify_unjoined_reader(sink_in_flight=busy, cancelled=cancelled)
        assert got is expected

def test_delivery_gate_reentrant_and_seal_barrier() -> None:
    gate, sealed = joins.DeliveryGate(), Event()
    assert gate.try_enter_sink()
    assert gate.try_enter_sink()
    gate.leave_sink()
    assert gate.sink_in_flight
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(lambda: sealed.wait() and gate.try_enter_sink())
        try:
            gate.seal()
            assert gate.is_sealed
            assert gate.sink_in_flight
        finally:
            sealed.set()
        assert attempt.result(timeout=5) is False
    gate.leave_sink()
    assert not gate.sink_in_flight
    assert not gate.try_enter_sink()

def test_deferred_reader_delivers_content_without_timeout(tmp_path: Path) -> None:
    writer = Mock(return_value=True)
    ctx = TurnContext(model="agy", effort="high", prompt="test")
    stream = AgyTurnStream(ctx, writer, options=TurnStreamOptions(sqlite_lane=True))
    with _armed(tmp_path, stream.handle_runner_effects) as (runner, released):
        stream.attach_runner(runner)
        with _blocked_poll(runner):
            stream.delta("content", "answer")
            writer.assert_called_once_with("content", "answer")
            assert runner.timed_out is False
            start = monotonic()
            assert runner.stop_and_drain(allow_final_drain=False) is False
            assert monotonic() - start < _CFG.join_timeout_s
            assert runner.is_reader_alive()
            released.assert_not_called()
        assert runner.finalize_exited()
        released.assert_called_once_with("c1", "turn")

def test_stalled_sink_raises_join_timeout(tmp_path: Path) -> None:
    entered, release = Event(), Event()
    def sink(_effects: tuple[FsmEffect, ...]) -> None:
        entered.set()
        _ = release.wait(5)
    row = ro.SqliteStepRow(1, 3, ProtoExtractStatus.OK, "x", 1, 1)
    snapshot = ro.SqliteSnapshot(ro.SqliteReadStatus.OK, (row,))
    read = patch.object(ro, "read_sqlite_snapshot", return_value=snapshot)
    with read, _armed(tmp_path, sink) as (runner, _):
        try:
            assert runner.start()
            assert entered.wait(5)
            assert runner.sink_in_flight
            with pytest.raises(BackendProtocolError, match="agy_sqlite_join_timeout"):
                _ = runner.stop_and_drain(allow_final_drain=True)
            assert runner.timed_out
        finally:
            release.set()

@pytest.mark.parametrize("before", [True, False])
def test_cancel_before_and_after_drain_raises_client_disconnected(
    tmp_path: Path, before: bool
) -> None:
    with _armed(tmp_path) as (runner, _):
        assert runner.start()
        cancelled = Mock(side_effect=[before, True])
        probe = patch.object(runner, "_is_cancelled", cancelled)
        with probe, pytest.raises(ResidentStreamError) as exc:
            _ = runner.stop_and_drain(allow_final_drain=True)
        assert exc.value.code == "client_disconnected"
        assert cancelled.call_count == (1 if before else 2)

def test_reap_bounded_frees_caller_and_caps_watchers() -> None:
    registry, close1, close2 = joins.QuarantineRegistry(), Mock(), Mock()
    first, second = _Reader(), _Reader("c2")
    registry.register_late([first], joins.DeferredHomeGuard([first], close1))
    registry.register_late([second], joins.DeferredHomeGuard([second], close2))
    try:
        assert not registry.reap_bounded(first, wait_s=0.05, max_watchers=1)
        assert first.waiting.wait(5)
        assert first.is_reader_alive()
        assert not registry.reap_bounded(second, wait_s=0.05, max_watchers=1)
        assert registry.stats() == (2, 1, 1)
        close1.assert_not_called()
        close2.assert_not_called()
    finally:
        first.release.set()
        second.release.set()
        if first.watcher is not None:
            first.watcher.join()
        _ = registry.sweep_orphans()
    assert registry.stats() == (0, 0, 0)
    close1.assert_called_once_with()
    close2.assert_called_once_with()

def test_deferred_home_guard_closes_once_after_all_finalized() -> None:
    first, second, cleanup = _Reader(), _Reader(), Mock()
    guard = joins.DeferredHomeGuard([first, second], cleanup)
    assert not guard.try_close()
    first.is_finalized = True
    assert not guard.try_close()
    cleanup.assert_not_called()
    second.is_finalized = True
    assert guard.try_close()
    assert not guard.try_close()
    cleanup.assert_called_once_with()

def test_await_cid_release_busy_then_succeeds() -> None:
    registry, reader = joins.QuarantineRegistry(), _Reader("c1")
    registry.register_late([reader], joins.DeferredHomeGuard([reader], Mock()))
    try:
        assert not registry.await_cid_release("c1", timeout_s=0.03)
    finally:
        reader.release.set()
    assert registry.await_cid_release("c1", timeout_s=0.03)
    assert reader.is_finalized

@pytest.mark.parametrize("accept", [True, False])
def test_handoff_late_readers_accept_and_fallback(accept: bool) -> None:
    registry, reader, cleanup = joins.QuarantineRegistry(), _Reader(), Mock()
    submit = Mock(return_value=accept)
    try:
        with patch.object(joins, "DEFAULT_QUARANTINE_REGISTRY", registry):
            ok = joins.handoff_late_readers(
                [reader], cleanup, submit=submit, max_watchers=1
            )
        assert ok is accept
        submit.assert_called_once()
        close = cast(Callable[[], None], submit.call_args_list[0].args[1])
        if accept:
            close()
            cleanup.assert_not_called()
            assert reader.reaps == 0
            reader.reap()
            close()
        assert reader.reaps == 1
        assert reader.is_finalized
        cleanup.assert_called_once_with()
    finally:
        reader.release.set()
        _ = registry.sweep_orphans()

def test_healthy_turns_not_capped_at_max_pending(tmp_path: Path) -> None:
    for _ in range(18):
        with _armed(tmp_path) as (runner, released):
            assert runner.start()
            assert runner.stop_and_drain(allow_final_drain=True)
            assert runner.is_finalized
            released.assert_called_once_with("c1", "turn")
        assert joins.DEFAULT_QUARANTINE_REGISTRY.stats() == (0, 0, 0)

def test_concurrent_finalize_releases_cid_once(tmp_path: Path) -> None:
    barrier, done, returned = Barrier(2, timeout=5), Event(), Event()
    with _armed(tmp_path) as (runner, released), ThreadPoolExecutor(2) as pool:
        with _blocked_poll(runner):
            assert runner.stop_and_drain(allow_final_drain=True) is False
        assert not runner.is_reader_alive()
        released.assert_not_called()
        original = cast(Callable[[str, str], None], released.side_effect)
        def release(cid: str, turn: str) -> None:
            assert not returned.wait(0.05)
            original(cid, turn)
            done.set()
        released.side_effect = release
        def finalize() -> bool:
            _ = barrier.wait()
            result = runner.finalize_exited()
            returned.set()
            assert done.is_set()
            return result
        calls = [pool.submit(finalize) for _ in range(2)]
        results = [call.result(timeout=5) for call in calls]
        assert any(results)
        assert runner.is_finalized
        released.assert_called_once_with("c1", "turn")

def test_sweep_orphans_keeps_entry_visible_during_finalize() -> None:
    registry = joins.QuarantineRegistry()
    reader = _park(registry, "c1")
    reader.finalize_gate = Event()
    reader.release.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        sweep = pool.submit(registry.sweep_orphans)
        try:
            assert reader.waiting.wait(5)
            assert not registry.await_cid_release("c1", timeout_s=0.02)
        finally:
            reader.finalize_gate.set()
        _ = sweep.result(timeout=5)
    assert reader.closed.is_set() and registry.stats() == (0, 0, 0)

def test_notify_exit_and_cid_filter_isolation() -> None:
    registry = joins.QuarantineRegistry()
    first, second = _park(registry, "c1"), _park(registry, "c2")
    second.release.set()
    assert not registry.await_cid_release("c1", timeout_s=0.02)
    assert not second.closed.is_set()
    first.release.set()
    registry.notify_exit(poll_s=0.02)
    assert first.closed.wait(5) and second.closed.wait(5)
