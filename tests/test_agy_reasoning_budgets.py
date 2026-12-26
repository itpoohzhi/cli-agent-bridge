"""NFR budgets of hub SQLite reasoning: limits, load, WAL, kill switch."""

from __future__ import annotations

import gc
import io
import itertools
import os
import sqlite3
import time
import tracemalloc
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path
from subprocess import Popen
from threading import Barrier, Event
from types import SimpleNamespace
from typing import cast

import pytest

# fmt: off
from adapters import agy_reasoning_runner as rr, agy_sqlite_ro as ro, agy_turn_stream as ts
from adapters.agy_cid_binding import AgyCidBinder, BindRequest, CidProvenance
from adapters.agy_runtime import AgyRuntime
from adapters.agy_turn_resume import AgyTurnResume
from core import agy_reasoning_flags as flags, agy_reasoning_fsm as fsm
from core.backend_adapter import TurnContext, TurnResult
from tests.test_agy_reasoning_runtime import Rig, rig as rig  # Reused fixture.

Policy = Callable[[], flags.SqliteReasoningFlagDecision]
Writer = Callable[[str, str], bool]
THINK, KIB, JSON_ON = "reasoning_content", 1024, '{"SQLITE_REASONING_ENABLED":true}'
CONNECT = sqlite3.connect  # Test writers bypass the open counter.

def _field(tag: bytes, data: bytes) -> bytes:
    size, head = len(data), bytearray()
    while size >= 0x80:
        head.append(size & 0x7F | 0x80)
        size >>= 7
    return tag + bytes((*head, size)) + data

def _put(db: sqlite3.Connection, start: int, *texts: str) -> None:
    for idx, text in enumerate(texts, start):
        blob = _field(b"\xa2\x01", _field(b"\x1a", text.encode()))
        _ = db.execute("INSERT INTO steps VALUES(?,15,3,?)", (idx, blob))

def _wal(directory: Path, cid: str, *texts: str) -> sqlite3.Connection:
    db = CONNECT(directory / f"{cid}.db", isolation_level=None)
    _ = db.executescript("PRAGMA journal_mode=WAL; CREATE TABLE steps("
                         "idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB)")
    _put(db, 0, *texts)
    return db

def _fd_count() -> int:
    _ = gc.collect()
    return len(os.listdir("/dev/fd"))

class Turn:  # Real runner and stream over one conversation.
    def __init__(self, directory: Path, cid: str, policy: Policy, binder: AgyCidBinder | None = None,
                 writer: Writer | None = None) -> None:
        self.events: list[tuple[str, str]] = []
        self.thought = Event()
        options = ts.TurnStreamOptions(sqlite_lane=True, policy_eval=policy)
        self.stream = ts.AgyTurnStream(TurnContext("m", "high", "hi"), writer or self.write, options=options)
        self.runner = rr.AgyReasoningRunner(rr.RunnerConfig(), self.stream.handle_runner_effects, binder, policy)
        self.request = BindRequest(uuid.uuid4().hex, cid, CidProvenance.NATIVE_CONTROL_FRAME, directory)

    def write(self, kind: str, text: str) -> bool:
        self.events.append((kind, text))
        if kind == THINK:
            self.thought.set()
        return True

    def arm(self) -> Turn:
        assert self.runner.arm(self.request)
        self.stream.attach_runner(self.runner)
        return self

@pytest.fixture
def policy(tmp_path: Path) -> Policy:
    path = tmp_path / "policy.json"
    _ = path.write_text(JSON_ON)
    return partial(rr.evaluate_sqlite_reasoning_policy, {}, config_path=path)

def test_limits_and_two_mib_turn_cap() -> None:
    runner, read, cap = rr.RunnerConfig(), ro.SqliteReadConfig(), 2048 * KIB
    assert (runner.active_poll_s, runner.idle_poll_s) == (0.1, 0.5)
    assert (runner.max_rows_per_tick, runner.max_tick_blobs_bytes) == (16, 256 * KIB)
    assert (runner.final_drain_budget_s, runner.join_timeout_s) == (0.12, 0.15)
    assert (read.max_rows, read.max_blob_bytes) == (16, 256 * KIB)
    assert max(runner.busy_timeout_ms, read.busy_timeout_ms) <= 50
    assert fsm.FsmConfig().max_turn_bytes == cap
    step, text = fsm.step_reasoning_fsm, "a" * (cap + 128 * KIB)
    state, _ = step(fsm.ReasoningFsmState(), fsm.InitializeTurn(True))
    state, _ = step(state, fsm.BindAnchor(0, 0, "test"))
    snap = fsm.ApplySnapshot(0, (fsm.StepDelta(0, 3, text, len(text)),), 0.0)
    state, effects = step(state, snap)
    sent = [e.text for e in effects if isinstance(e, fsm.EmitReasoningDelta)]
    assert len("".join(sent)) == state.total_emitted_bytes == cap
    assert effects[-1] == fsm.StopPollingEffect("turn_cap_reached")
    assert step(state, snap)[1] == (fsm.DropSnapshotEffect("terminal_barrier"),)

def _serve(turn: Turn, barrier: Barrier) -> TurnResult:
    assert turn.arm().runner.start() and turn.thought.wait(5)
    _ = barrier.wait(5)  # The whole batch is in flight here.
    turn.stream.delta("content", "done")
    result = turn.stream.result()
    assert turn.runner.stop_and_drain()
    return result

def _batch(directory: Path, policy: Policy, binder: AgyCidBinder, size: int) -> None:
    names = [uuid.uuid4().hex for _ in range(size)]
    dbs = [_wal(directory, name, f"r-{name}") for name in names]
    turns = [Turn(directory, name, policy, binder) for name in names]
    try:
        with ThreadPoolExecutor(size) as pool:
            results = list(pool.map(partial(_serve, barrier=Barrier(size)), turns))
    finally:
        _ = [db.close() for db in dbs]
    for name, turn, result in zip(names, turns, results, strict=True):
        assert turn.events == [(THINK, f"r-{name}"), ("content", "done")]
        assert result.reasoning == f"r-{name}"
        assert turn.runner.metrics().joined and not turn.runner.metrics().active_conn

@pytest.mark.parametrize("total", [32, 128])
def test_load_does_not_leak(tmp_path: Path, policy: Policy, total: int) -> None:
    directory, binder = tmp_path.resolve(), AgyCidBinder()
    _batch(directory, policy, binder, 1)
    before = _fd_count()
    for _ in range(total // 32):
        _batch(directory, policy, binder, 32)
    assert _fd_count() == before

def test_generations_on_one_wal_never_replay(tmp_path: Path, policy: Policy) -> None:
    directory, binder = tmp_path.resolve(), AgyCidBinder()
    db = _wal(directory, "cid", "seed")
    try:
        for generation in range(1, 33):
            assert ro.read_sqlite_max_idx(directory / "cid.db").max_idx == generation - 1
            turn, rival = (Turn(directory, "cid", policy, binder) for _ in range(2))
            anchor = replace(turn.request, provenance=CidProvenance.PRE_SPAWN_RESUME, is_resumed=True)
            turn.request = replace(anchor, generation=generation, watermark=generation)
            assert turn.arm() and not rival.runner.arm(rival.request)  # The CID is leased.
            _put(db, generation, f"g{generation}")
            assert turn.stream.result().reasoning == f"g{generation}"
            assert turn.events == [(THINK, f"g{generation}")] and not rival.events
            assert turn.runner.metrics().joined
    finally:
        db.close()

def test_idle_polls_are_fast_and_leave_no_trace(tmp_path: Path, policy: Policy) -> None:
    directory = tmp_path.resolve()
    db = _wal(directory, "cid", "steady")
    try:
        turn = Turn(directory, "cid", policy).arm()
        _ = turn.runner.poll_once()
        wal, spent = directory / "cid.db-wal", list[float]()
        before = _fd_count(), wal.stat().st_size
        for _ in range(200):
            began = time.perf_counter()
            _ = turn.runner.poll_once()
            spent.append(time.perf_counter() - began)
        assert (_fd_count(), wal.stat().st_size) == before
        assert sorted(spent[:128])[int(0.95 * 128)] <= 0.002  # p95 of 128 ticks.
        metrics = turn.runner.metrics()
        assert (metrics.polls, metrics.busy_count, metrics.error_count) == (201, 0, 0)
        assert turn.events == [(THINK, "steady")] and turn.runner.stop_and_drain()
    finally:
        db.close()

UNMET = pytest.mark.xfail(reason="CLM-05 busy<=60ms is not met in rollback-journal mode: 200-250 ms on macOS")

@pytest.mark.parametrize(("journal", "lock", "status", "bound_s"), [("wal", "IMMEDIATE", "ok", 0.05),
                         pytest.param("delete", "EXCLUSIVE", "busy", 0.06, marks=UNMET)])
def test_writer_lock_cost(tmp_path: Path, journal: str, lock: str, status: str, bound_s: float) -> None:
    db = _wal(tmp_path, "cid", "committed")
    try:
        _ = db.executescript(f"PRAGMA journal_mode={journal}; BEGIN {lock}")
        _put(db, 1, "pending")
        began = time.perf_counter()
        snapshot = ro.read_sqlite_snapshot(tmp_path.resolve() / "cid.db")
        assert time.perf_counter() - began < bound_s
        assert snapshot.status.value == status
        assert [row.text for row in snapshot.rows] == ["committed"] * (status == "ok")
    finally:
        db.close()

def test_hung_client_does_not_block_cancel(tmp_path: Path, policy: Policy) -> None:
    directory = tmp_path.resolve()
    entered, release = Event(), Event()

    def hung(kind: str, text: str) -> bool:
        return entered.set() or release.wait(5)

    before = _fd_count()
    db = _wal(directory, "cid", "slow")
    turn = Turn(directory, "cid", policy, writer=hung)
    try:
        assert turn.arm().runner.start() and entered.wait(2)
        began = time.perf_counter()
        turn.stream.cancel_hard()
        assert time.perf_counter() - began < 0.2
        # The join is bounded and the lease stays while the write hangs.
        assert not turn.runner.stop_and_drain(allow_final_drain=False)
        assert time.perf_counter() - began < 0.4 and not turn.runner.metrics().active_conn
    finally:
        release.set()
        db.close()
    assert turn.runner.stop_and_drain(allow_final_drain=False)
    assert turn.runner.metrics().joined and _fd_count() == before

def test_oversized_step_is_never_materialised(tmp_path: Path) -> None:
    db = _wal(tmp_path, "cid", "x" * (4096 * KIB), "tail")
    path, peaks = tmp_path.resolve() / "cid.db", list[int]()
    try:
        for cap in (256 * KIB, 8192 * KIB):  # The second read is the control.
            config = ro.SqliteReadConfig(max_blob_bytes=cap)
            tracemalloc.start()
            try:
                big, tail = ro.read_sqlite_snapshot(path, config=config).rows
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
            assert big.blob_oversized == (cap == 256 * KIB) and tail.text == "tail"
            assert big.raw_byte_len > 4096 * KIB
    finally:
        db.close()
    assert peaks[0] < 256 * KIB and peaks[1] > 4096 * KIB

def test_tick_is_bounded_by_rows_and_bytes(tmp_path: Path, policy: Policy) -> None:
    directory = tmp_path.resolve()
    texts = [chr(ord("a") + i) * 20000 for i in range(20)]
    db = _wal(directory, "cid", *texts)
    try:
        path = directory / "cid.db"
        snapshot = ro.read_sqlite_snapshot(path)
        assert len(snapshot.rows) == 13 and snapshot.reason == "budget_deferred"
        tail = ro.read_sqlite_snapshot(path, watermark=13)
        assert snapshot.status is tail.status is ro.SqliteReadStatus.OK and not tail.reason
        assert [(row.idx, row.text) for row in (*snapshot.rows, *tail.rows)] == list(enumerate(texts))
        turn = Turn(directory, "cid", policy).arm()
        _ = turn.runner.poll_once()
        first = turn.runner.metrics()
        assert (first.rows_read, first.emitted_bytes) == (13, 13 * 20000)
        _ = turn.runner.poll_once()
        assert [text for _, text in turn.events] == texts and turn.runner.stop_and_drain()
    finally:
        db.close()

class Child:  # CLI double that creates its conversation when the prompt arrives.
    pid, stderr = 2**30, None
    def __init__(self, directory: Path, cid: str, barrier: Barrier) -> None:
        self.directory, self.cid, self.barrier = directory, cid, barrier
        read, write = os.pipe()
        self.stdout, self.out = io.FileIO(read, "r"), io.FileIO(write, "w")
        self.stdin, self.db = self, cast("sqlite3.Connection | None", None)

    def write(self, data: bytes) -> int:
        _ = self.barrier.wait(5)  # All turns are in flight before any answers.
        self.db = _wal(self.directory, self.cid, "thought")
        control = f'{{"type":"step_update","conversation_id":"{self.cid}"}}\n'.encode()
        _ = self.out.write(control + b'{"type":"result","result":"echo"}\n')
        return len(data)

    flush = close = lambda self: None

    def wait(self, timeout: float | None = None) -> int:
        self.out.close()
        _ = self.db and self.db.close()
        return 0

def _execute(runtime: AgyRuntime, number: int) -> tuple[TurnResult, list[str]]:
    who, ctx = SimpleNamespace(scoped_session_id=f"s{number}", ephemeral=False), TurnContext("m", "high", "hi")
    ctx = replace(ctx, conversation_ephemeral=False, resident_identity=who)
    kinds: list[str] = []
    return runtime.execute_turn(ctx, lambda kind, text: not kinds.append(kind)), kinds

@pytest.mark.parametrize("veto", ["1", "0"])  # "1" proves the opens are real.
def test_env_kill_switch_under_load(rig: Rig, monkeypatch: pytest.MonkeyPatch, veto: str | None) -> None:
    monkeypatch.setenv(flags.SQLITE_REASONING_ENV_KEY, veto)
    serial, barrier = itertools.count(), Barrier(32)

    def spawn(argv: list[str], **kwargs: object) -> Popen[bytes]:
        return cast(Popen[bytes], cast(object, Child(rig.directory, f"cid-{next(serial)}", barrier)))

    rig.directory.mkdir(parents=True)
    rig.runtime.shutdown()
    monkeypatch.setattr(rig, "spawn", spawn)
    rig.runtime = rig.build(AgyTurnResume(enabled=lambda: False))
    with ThreadPoolExecutor(32) as pool:
        done = list(pool.map(partial(_execute, rig.runtime), range(32)))
    on = veto == "1"
    thought = "thought" if on else ""
    assert [(r.text, r.reasoning) for r, _ in done] == [("echo", thought)] * 32
    assert sum(kinds.count(THINK) for _, kinds in done) == 32 * on and bool(rig.opens) is on
    assert rig.health()["sqlite_reasoning_mode"] == ("live" if on else "off")
