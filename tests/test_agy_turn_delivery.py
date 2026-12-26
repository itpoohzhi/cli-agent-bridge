"""Cycle 2 regressions at the AGY runtime, SQLite and stream boundaries."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from adapters import agy_runtime as rt
from adapters import agy_turn_delivery as td
from adapters.agy_cid_binding import BindingDecision, BindRequest
from adapters.agy_reasoning_runner import RunnerConfig
from adapters.agy_turn_resume import AgyTurnResume
from core.agy_clean_home import AgyTurnIsolation
from core.backend_adapter import BackendProtocolError, TurnContext
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.stdio_resident.runtime_types import ResidentStreamError
from tests.test_agy_reasoning_runtime import ANSWER, RESULT, THINK, Process, Rig
from tests.test_agy_reasoning_runtime import rig as rig


def _seed_pair(rig: Rig) -> TurnContext:
    # Separate store keys can legitimately resume the same native CID.
    other = SimpleNamespace(scoped_session_id="other", ephemeral=False)
    initial = replace(rig.ctx, resident_identity=other)
    rig.resume()
    owner, rig.ctx = rig.ctx, initial
    rig.resume()
    rig.started.clear()
    return owner


@pytest.mark.parametrize("injected", [False, True])
def test_busy_cannot_even_read_watermark(rig: Rig, injected: bool) -> None:
    anchor = partial(td._read_anchor, directory=rig.directory, config_path=rig.path)
    provider = Mock(side_effect=anchor)
    if injected:
        rig.runtime.shutdown()
        rig.runtime = rig.build(AgyTurnResume(anchor_provider=provider))
    owner = _seed_pair(rig)
    binder = rig.runtime._cid_binder
    bind, connect = binder.admit_and_bind, sqlite3.connect
    decisions: list[str] = []
    overlap = Event()

    def record(req: BindRequest) -> BindingDecision:
        assert req.is_resumed and req.cid == "cid"
        result = bind(req)
        decisions.append(result.status.value)
        return result

    def race(path: str, **kw: object) -> sqlite3.Connection:
        if not overlap.is_set():
            overlap.set()
            with ThreadPoolExecutor(1) as pool, patch.object(rig, "put"):
                rival = pool.submit(rig.turn).result(timeout=2)
            assert not rival.reasoning and rig.events == [ANSWER]
            assert not rig.opens and not rig.started
        return connect(path, **kw)

    with patch.object(binder, "admit_and_bind", record), patch("sqlite3.connect", race):
        result = rig.runtime.execute_turn(owner, rig.write)
    assert sorted(decisions) == ["admitted", "cid_busy"]
    assert provider.call_count == int(injected)
    assert len(rig.opens) >= 2 and result.reasoning == "new"


@pytest.mark.parametrize("cancel", [False, True])
def test_failed_provider_releases_cid(rig: Rig, cancel: bool) -> None:
    event = Event()

    def fail(cid: str) -> int:
        if cancel:
            event.set()
            return 1
        raise sqlite3.OperationalError

    provider = Mock(side_effect=fail)
    rig.runtime.shutdown()
    rig.runtime = rig.build(AgyTurnResume(anchor_provider=provider))
    owner = replace(_seed_pair(rig), cancel_event=event)
    with patch.object(rig, "put"):
        if cancel:
            with pytest.raises(ResidentStreamError, match="client_disconnected"):
                rig.runtime.execute_turn(owner, rig.write)
        else:
            assert not rig.runtime.execute_turn(owner, rig.write).reasoning
    provider.assert_called_once_with("cid")
    assert not rig.opens and not rig.started
    provider.side_effect, provider.return_value = None, 1
    assert rig.turn().reasoning == "new" and provider.call_count == 2


@pytest.mark.parametrize("env", [False, True])
def test_veto_after_arm(rig: Rig, monkeypatch: pytest.MonkeyPatch, env: bool) -> None:
    rig.resume()
    arm = td.TurnRunner.arm

    def revoke(reader: td.TurnRunner, request: BindRequest) -> bool:
        assert arm(reader, request)
        if env:
            monkeypatch.setenv("AGY_SQLITE_REASONING_ENABLED", "0")
        else:
            rig.path.write_text('{"SQLITE_REASONING_ENABLED":false}')
        return True

    with patch.object(td.TurnRunner, "arm", revoke):
        assert not rig.turn().reasoning and rig.resumed
    assert not rig.opens and rig.events == [ANSWER]


def test_late_cid_cannot_publish_synthetic_row(rig: Rig) -> None:
    rig.ctx = replace(rig.ctx, prompt="x" * HARD_FRAME_CLAMP_BYTES)
    write = Process.write

    def synthetic(proc: Process, data: bytes) -> int:
        if b"ACK_ONLY" in data:
            rig.put(0, "synthetic-only")
        return write(proc, data)

    with patch.object(Process, "write", synthetic):
        result = rig.turn()
    assert rig.acks == 1 and rig.db and not rig.resumed
    assert not rig.started and not rig.opens and not result.reasoning
    assert rig.events == [ANSWER] and result.text == "echo"


@pytest.mark.parametrize("post_ack", [False, True])
def test_cancel_during_max_idx(rig: Rig, post_ack: bool) -> None:
    rig.resume(chunks=post_ack)
    assert rig.db
    # Force a scan long enough to trigger the production progress handler.
    rig.db.executescript("""
        ALTER TABLE steps RENAME TO seed;
        CREATE TABLE steps AS SELECT * FROM seed;
        WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<4096)
        INSERT INTO steps(idx) SELECT i FROM n;
    """)
    event = Event()
    rig.ctx = replace(rig.ctx, cancel_event=event)
    interrupted: list[sqlite3.Connection] = []

    class Reader(sqlite3.Connection):
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            if "MAX(idx)" in sql and rig.acks == int(post_ack):
                self.set_trace_callback(lambda _: event.set())
            try:
                return super().execute(sql, *args)
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
                interrupted.append(self)
                raise

    with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Reader)):
        with pytest.raises(ResidentStreamError, match="client_disconnected"):
            rig.turn()
    assert event.is_set() and len(interrupted) == 1 and not rig.events
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        interrupted[0].execute("SELECT 1")


def test_cold_rejects_existing_without_enumeration(rig: Rig) -> None:
    rig.put(0, "foreign")
    for n in range(160):
        (rig.directory / f"{n}.db").touch()
    with patch("os.listdir") as ls, patch("os.scandir") as scan:
        assert not rig.turn().reasoning
    ls.assert_not_called()
    scan.assert_not_called()
    assert rig.events == [ANSWER] and not rig.opens and not rig.started


def _watch_cleanup(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, entered: Event, done: Event
) -> Mock:
    calls = Mock(wraps=rig.runtime, home_exit=Mock(), join_spy=Mock())
    monkeypatch.setattr(rig.runtime, "_release_process", calls._release_process)
    monkeypatch.setattr(rig.runtime, "_join", calls._join)

    @contextmanager
    def isolation(*args: object, **kwargs: object) -> Iterator[AgyTurnIsolation]:
        with TemporaryDirectory(dir=rig.home) as child:
            rig.directory = Path(child) / rig.directory.relative_to(rig.home)
            rig.home = Path(child)
            try:
                yield AgyTurnIsolation({"HOME": child}, None, (), False, False)
            finally:
                thread = rig.started[-1]._thread
                calls.home_exit(thread and thread.is_alive())
        done.set()

    def select(read: list[object], w: object, e: object, wait: float) -> tuple[object]:
        if rig.started:
            assert entered.wait(1)
            thread = rig.started[-1]._thread
            assert thread
            calls.join_spy.side_effect = thread.join
            monkeypatch.setattr(thread, "join", calls.join_spy)
            if cancel := rig.ctx.cancel_event:
                cancel.set()
            rig.out.write(RESULT)
        return (read,)

    monkeypatch.setattr(rt.select, "select", select)
    monkeypatch.setattr(rt, "prepare_agy_turn_isolation", isolation)
    return calls


@pytest.mark.parametrize("query", [False, True])
def test_stalled_reader(rig: Rig, monkeypatch: pytest.MonkeyPatch, query: bool) -> None:
    entered, release, done = Event(), Event(), Event()
    calls = _watch_cleanup(rig, monkeypatch, entered, done)
    rig.hold, connect, cfg = True, sqlite3.connect, RunnerConfig()

    def stall(*_: str) -> bool:
        entered.set()
        return release.wait(3)

    def trace(path: str, **kw: object) -> sqlite3.Connection:
        conn = connect(path, **kw)
        conn.set_trace_callback(lambda sql: sql.startswith("SELECT") and stall())
        return conn

    if query:
        rig.ctx = replace(rig.ctx, cancel_event=Event())
        monkeypatch.setattr(sqlite3, "connect", trace)
        error, reason, sink = ResidentStreamError, "client_disconnected", rig.write
    else:
        error, reason, sink = BackendProtocolError, "agy_sqlite_join_timeout", stall
    try:
        with pytest.raises(error, match=reason):
            rig.runtime.execute_turn(rig.ctx, sink)
        budget = cfg.join_timeout_s - (0 if query else cfg.final_drain_budget_s)
        assert 0 <= calls.join_spy.call_args_list[0].args[0] <= budget
        assert rig.child.is_dir() and not rig.started[-1].metrics().joined
    finally:
        worker = td.DEFAULT_LATE_REAPER._worker
        release.set()
        assert done.wait(1)
        if worker is not None:
            worker.join(2)
            assert not worker.is_alive()
    names = [c[0] for c in calls.mock_calls]
    blocking = calls.mock_calls.index(call.join_spy())
    assert names.index("_release_process") < names.index("_join") < blocking
    calls.home_exit.assert_called_once_with(False)
    assert not rig.child.exists() and not rig.events


@pytest.mark.parametrize(
    "enabled,cap,end", [(False, 400, 65), (True, 400, 110), (True, 90, 90)]
)
def test_activity_window(rig: Rig, enabled: bool, cap: int, end: int) -> None:
    rig.path.write_text(
        f'{{"SQLITE_REASONING_ENABLED":{str(enabled).lower()},"ext_max_timeout_s":{cap},'
        '"first_token_timeout_s":300,"ext_idle_timeout_s":60}'
    )
    assert rig.runtime.config_resolver.reload().ok
    now = 0.0
    rig.hold, rig.runtime._clock = True, lambda: now

    def start(reader: td.TurnRunner) -> None:
        rig.started.append(reader)
        reader.poll_once()

    def select(read: list[object], w: object, e: object, wait: float) -> tuple[object]:
        nonlocal now
        if not now:
            now = 5
            if not enabled:
                rig.out.write(b'{"delta":"first"}\n')
            return (read,)
        if enabled and now == 5:
            now = 50
            rig.put(1, "second")
            rig.started[0].poll_once()
        else:
            now += wait
        return ([],)

    with (
        patch.object(rt.select, "select", select),
        patch.object(td.TurnRunner, "start", start),
        pytest.raises(BackendProtocolError, match="agy_stream_timeout"),
    ):
        rig.turn()
    thoughts = [(THINK, "fresh"), (THINK, "second")]
    assert now == end
    assert rig.events == (thoughts if enabled else [("content", "first")])
