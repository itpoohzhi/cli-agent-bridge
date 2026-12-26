"""Cycle 3. Границы ACK, владение HOME и окно первого события stdout."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from adapters import agy_runtime as rt
from adapters import agy_turn_delivery as td
from adapters.agy_cid_binding import BindRequest, CidProvenance
from adapters.agy_late_reaper import BoundedLateReaper, DEFAULT_LATE_REAPER
from adapters.agy_turn_resume import AgyTurnResume
from core.agy_clean_home import AgyTurnIsolation
from core.stdio_resident.runtime_types import ResidentStreamError
from tests.test_agy_reasoning_runtime import ANSWER, THINK, Rig
from tests.test_agy_reasoning_runtime import rig as rig


def _trace_sql(mp: pytest.MonkeyPatch, trace: Callable[[str], object]) -> None:
    connect = sqlite3.connect

    def traced(path: str, **kwargs: object) -> sqlite3.Connection:
        conn = connect(path, **kwargs)
        conn.set_trace_callback(trace)
        return conn

    mp.setattr(sqlite3, "connect", traced)


class _Stall:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.entered, self.release, self.closed = Event(), Event(), Event()
        self.exit, self.reaping = Mock(), Mock()

    @contextmanager
    def isolation(self, *args: object, **kwargs: object) -> Iterator[AgyTurnIsolation]:
        rig = self.rig
        with TemporaryDirectory(dir=rig.home) as child:
            rig.directory = Path(child) / rig.directory.relative_to(rig.home)
            rig.put(0, "old")
            try:
                yield AgyTurnIsolation({"HOME": child}, None, (), False, False)
            finally:
                thread = rig.started[-1]._thread
                self.exit(thread and thread.is_alive())
        self.closed.set()

    def trace(self, sql: str) -> None:
        if sql.startswith("SELECT idx"):
            self.entered.set()
            self.release.wait(5)


def _stall_before_ack(rig: Rig, mp: pytest.MonkeyPatch, gone: bool) -> _Stall:
    rig.resume(chunks=True)
    assert rig.db
    rig.db.close()
    rig.db = None
    rig.started.clear()
    stall = _Stall(rig)
    complete, reap = td.TurnRunner.complete_ack, td.TurnRunner.reap
    _trace_sql(mp, stall.trace)
    # Два успешных открытия (resume и reader), затем отказ watermark после ACK.
    rig.fail_open = 3
    rig.ctx = replace(rig.ctx, client_gone=lambda: gone and len(rig.opens) == 3)

    def early(reader: td.TurnRunner, generation: int, anchor: int) -> None:
        complete(reader, generation, anchor)
        # Воспроизводим уже начатый SELECT до входа в синтетический ACK.
        assert generation == 1 and reader.start() and stall.entered.wait(2)

    owner = current_thread()

    def observe(reader: td.TurnRunner) -> None:
        stall.reaping(current_thread(), rig.child.is_dir(), reader.timed_out)
        if current_thread() is owner:
            stall.release.set()
        reap(reader)

    mp.setattr(rt, "prepare_agy_turn_isolation", stall.isolation)
    mp.setattr(td.TurnRunner, "complete_ack", early)
    mp.setattr(td.TurnRunner, "reap", observe)
    return stall


def _reaper(mp: pytest.MonkeyPatch, mode: str) -> BoundedLateReaper:
    if mode in ("accepted", "gone"):
        assert td.DEFAULT_LATE_REAPER is DEFAULT_LATE_REAPER
        return DEFAULT_LATE_REAPER
    reaper = BoundedLateReaper(max_pending=0 if mode == "full" else 1)
    mp.setattr(td, "DEFAULT_LATE_REAPER", reaper)
    if mode == "start_error":
        worker = Mock()
        worker.start.side_effect = RuntimeError
        mp.setattr("adapters.agy_late_reaper.Thread", Mock(return_value=worker))
    return reaper


@pytest.mark.parametrize("mode", ["accepted", "gone", "full", "start_error"])
def test_post_ack_stalled_reader(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    stall = _stall_before_ack(rig, monkeypatch, mode == "gone")
    reaper = _reaper(monkeypatch, mode)
    refused = mode in ("full", "start_error")
    submit = Mock(wraps=reaper.submit)
    monkeypatch.setattr(reaper, "submit", submit)
    try:
        if mode == "gone":
            with pytest.raises(ResidentStreamError) as error:
                rig.turn()
            assert error.value.code == "client_disconnected"
            assert not rig.events and rig.db
            assert rig.db.execute("SELECT MAX(idx) FROM steps").fetchone() == (1,)
        else:
            result = rig.turn()
            assert (result.state, result.text, result.reasoning) == ("done", "echo", "")
            assert rig.events == [ANSWER]
        assert (rig.acks, len(rig.opens)) == (1, 3)
        submit.assert_called_once()
        assert submit.call_args.args[0] == rig.started
        if refused:
            assert stall.closed.is_set()
        else:
            assert rig.child.is_dir() and not rig.started[0].metrics().joined
            stall.exit.assert_not_called()
    finally:
        worker = reaper._worker
        stall.release.set()
        assert stall.closed.wait(2)
        if worker is not None:
            worker.join(2)
    if not refused:
        assert worker is not None and not worker.is_alive()
    assert not rig.child.exists()
    stall.exit.assert_called_once_with(False)
    expected = current_thread() if refused else worker
    stall.reaping.assert_called_once_with(expected, True, True)


@pytest.mark.parametrize("injected", [True, False])
@pytest.mark.parametrize("busy", [True, False])
def test_resume_barrier_sources(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, injected: bool, busy: bool
) -> None:
    reads: list[tuple[str, int, bool]] = []

    def record(source: str) -> int:
        reads.append((source, rig.spawns, "cid" in binder._leases))
        return 2

    if injected:
        rig.runtime.shutdown()
        rig.runtime = rig.build(AgyTurnResume(anchor_provider=record))
    binder = rig.runtime._cid_binder
    rig.resume()
    rig.started.clear()
    held = BindRequest(
        "owner", "cid", CidProvenance.PRE_SPAWN_RESUME, rig.directory, is_resumed=True
    )
    if busy:
        assert binder.admit_and_bind(held).bound
    _trace_sql(monkeypatch, lambda sql: "MAX(idx)" in sql and record("sql"))
    try:
        result = rig.turn()
    finally:
        binder.release("cid", "owner")
    assert rig.resumed
    assert result.text == "echo"
    if busy:
        assert reads == []
        assert not rig.started and not rig.opens
        assert rig.events == [ANSWER]
        return
    assert reads == [("cid" if injected else "sql", 1, True)]
    state = rig.started[0]._state
    assert state.generation == 1
    assert not state.in_synthetic_ack
    assert state.watermark == (2 if injected else 1)
    assert rig.events == [(THINK, "new"), ANSWER]


def test_modified_preexisting_db(tmp_path: Path) -> None:
    db = tmp_path / "cid.db"
    db.touch()
    spawn_wall_ns = time.time_ns()
    # На ФС с грубыми часами запись может попадать в тот же тик.
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        db.write_bytes(b"modified after spawn")
        info = db.stat()
        if min(info.st_mtime_ns, info.st_ctime_ns) > spawn_wall_ns:
            break
    else:
        pytest.fail("mtime/ctime не продвинулись за момент запуска")
    assert td._preexisting(tmp_path, "cid", spawn_wall_ns) is True


def test_unknown_birth_time_fails_closed(tmp_path: Path) -> None:
    info = SimpleNamespace(st_mtime_ns=20, st_ctime_ns=20)
    with patch.object(td.os, "lstat", return_value=info):
        assert td._preexisting(tmp_path, "cid", 10) is True


def test_failed_watermark_preserves_stdout_window(rig: Rig) -> None:
    rig.resume()
    rig.started.clear()
    rig.fail_open = 1
    now = 0.0
    rig.runtime._clock = lambda: now
    first = rig.runtime.config_resolver.snapshot().first_token_timeout_s
    connect = sqlite3.connect
    waits: list[float] = []

    def slow_failure(path: str, **kwargs: object) -> sqlite3.Connection:
        nonlocal now
        assert rig.spawns == 1
        now = first
        return connect(path, **kwargs)

    def ready(read: list[object], w: object, e: object, wait: float) -> tuple[object]:
        nonlocal now
        waits.append(wait)
        now += first / 2
        return (read,)

    with (
        patch.object(sqlite3, "connect", slow_failure),
        patch.object(rt.select, "select", ready),
    ):
        result = rig.turn()
    assert waits == [first] and rig.resumed
    assert len(rig.opens) == 1 and not rig.started
    assert result.text == "echo" and not result.reasoning and rig.events == [ANSWER]
