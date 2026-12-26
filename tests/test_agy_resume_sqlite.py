from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from subprocess import Popen
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast

import pytest

from adapters.agy_cid_binding import AgyCidBinder, BindRequest, CidProvenance
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeStreamTainted
from adapters.agy_turn_resume import AgyTurnResume, ResumeAttempt, ResumeRequest
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from core import agy_reasoning_flags as flags
from core import agy_reasoning_fsm as fsm
from core.backend_adapter import BackendProtocolError, TurnContext, TurnResult
from core.stdio_resident.runtime_types import ResidentStreamError
from core.turn_usage import UsageUpdate

# fmt: off
KEY, THINK = flags.SQLITE_REASONING_JSON_KEY, "reasoning_content"
CALL = {"id": "call_1", "function": {"name": "run", "arguments": "{}"}}
SILENT = TurnStreamOptions(sqlite_lane=True, mark_emitted=pytest.fail)
SQL = "TABLE steps (idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload)"
IDENTITY = SimpleNamespace(scoped_session_id="scoped", ephemeral=False)
PROC = cast("Popen[bytes]", cast(object, SimpleNamespace(wait=lambda timeout: 0)))

def _policy(enabled: bool = True) -> flags.SqliteReasoningFlagDecision:
    return flags.resolve_sqlite_reasoning_flag({KEY: enabled})

def _ctx(emulate: bool = False, **extra: Any) -> TurnContext:
    extra["tool_schemas"] = {"run": {"type": "object"}} if emulate else None
    return TurnContext("m", "e", "p", emulate_tools=emulate, **extra)

def _delta(text: str) -> tuple[fsm.FsmEffect, ...]:
    emit = fsm.EmitReasoningDelta(0, text, 0, True)
    return fsm.CommitReasoningDelivery(0, 0), emit, fsm.ExtendSlidingWindow(42.0)

class Client:
    def __init__(self, accept: int = 10_000) -> None:
        self.accept, self.deadlines = accept, list[float]()
        self.log: list[tuple[str, str]] = []

    def write(self, kind: str, value: str) -> bool:
        self.log.append((kind, value))
        return len(self.writes()) <= self.accept

    def writes(self) -> list[tuple[str, str]]:
        return [entry for entry in self.log if entry[0] != "mark"]

    def stream(self, ctx: TurnContext | None = None, **options: Any) -> AgyTurnStream:
        options.setdefault("mark_emitted", lambda: self.log.append(("mark", "")))
        options.setdefault("extend_deadline", self.deadlines.append)
        opts = TurnStreamOptions(sqlite_lane=True, **options)
        return AgyTurnStream(ctx or _ctx(), self.write, options=opts)

class Db:
    def __init__(self, root: Path) -> None:
        self.dir, self.binder = root.resolve(), AgyCidBinder()
        self.conn = sqlite3.connect(self.dir / "cid.db", isolation_level=None)
        self.conn.executescript(f"PRAGMA journal_mode=WAL; CREATE {SQL}")

    def put(self, idx: int, text: str) -> None:
        body = text.encode()
        for tag in (b"\x1a", b"\xa2\x01"):  # Protobuf fields, 3-byte varint length.
            size = len(body)
            head = bytes((size & 127 | 128, size >> 7 & 127 | 128, size >> 14))
            body = tag + head + body
        self.conn.execute("REPLACE INTO steps VALUES(?,15,3,?)", (idx, body))

    def attach(self, stream: AgyTurnStream, *, watermark: int = 0, poll_s: float = 5.0) -> AgyReasoningRunner:
        config = RunnerConfig(active_poll_s=poll_s, idle_poll_s=poll_s)
        sink = stream.handle_runner_effects
        runner = AgyReasoningRunner(config, sink, self.binder, _policy)
        source = CidProvenance.PRE_SPAWN_RESUME
        request = BindRequest("t", "cid", source, self.dir, watermark=watermark)
        assert runner.arm(request)
        stream.attach_runner(runner)
        return runner

@pytest.fixture
def db(tmp_path: Path) -> Iterator[Db]:
    bench = Db(tmp_path)
    yield bench
    bench.conn.close()

def _until(ready: Callable[[], bool]) -> None:
    limit = time.monotonic() + 3
    while not ready():
        assert time.monotonic() < limit
        time.sleep(0.001)

def _settle(attempt: ResumeAttempt) -> TurnResult:
    frames = [{"type": "init", "conversation_id": "cid"}, {"type": "result"}]
    list(attempt.guard.wrap(map(json.dumps, frames)))
    return attempt.settle(PROC, TurnResult(state="done", rc=0, text="echo"))

def _resumed_turn(execute: Callable[[ResumeAttempt], TurnResult]) -> TurnResult:
    resume = AgyTurnResume(enabled=lambda: True, anchor_provider=lambda _: 1)
    ctx = _ctx(True, resident_identity=IDENTITY, conversation_ephemeral=False)
    follow_up = "u0\n\n[assistant]\necho\n\n[user]\nu1"
    resume.run(ResumeRequest(ctx, "u0", "repo", False), _settle)
    return resume.run(ResumeRequest(ctx, follow_up, "repo", False), execute)
# fmt: on


@pytest.mark.parametrize("emulate", [False, True])
@pytest.mark.parametrize("returns_none", [False, True])
def test_legacy_lane_keeps_stdout_behaviour(emulate: bool, returns_none: bool) -> None:
    client, seen = Client(), list[str]()
    writer = (lambda k, v: client.log.append((k, v))) if returns_none else client.write
    stream = AgyTurnStream(_ctx(emulate, on_activity=seen.append), writer)
    stream.handle_runner_effects(_delta("ignored"))
    stream.delta(THINK, "think")
    stream.delta("content", "answer")
    stream.observe_usage(UsageUpdate(input_tokens=7, output_tokens=3))
    stream.tool_calls([CALL])
    result = stream.finish()
    assert client.log == [(THINK, "think"), (THINK if emulate else "content", "answer")]
    assert result.reasoning == ("thinkanswer" if emulate else "think")
    assert seen == [THINK, "content", "tool_calls"] and stream.usage.input_tokens == 7
    assert bool(result.tool_calls) is emulate and stream.runner_joined()
    assert result.text == ("" if emulate else "answer")


@pytest.mark.parametrize("emulate", [False, True])
def test_sqlite_is_the_only_reasoning_source(emulate: bool) -> None:
    client, seen = Client(), list[str]()
    stream = client.stream(_ctx(emulate, on_activity=seen.append))
    stream.delta(THINK, "stdout")
    assert client.log == [] and seen == [THINK]
    stream.handle_runner_effects(_delta("sql"))
    stream.handle_runner_effects(_delta("ite"))
    assert client.log == [("mark", ""), (THINK, "sql"), (THINK, "ite")]
    assert client.deadlines == [42.0] * 2 and stream.result().reasoning == "sqlite"
    silent = AgyTurnStream(_ctx(emulate), None, options=SILENT)  # Nothing to taint.
    silent.delta(THINK, "stdout")
    silent.handle_runner_effects(_delta("kept"))
    assert silent.result().reasoning == "kept"


def test_flag_off_between_read_and_write(db: Db) -> None:
    client = Client()
    stream = client.stream(policy_eval=lambda: _policy(False))
    db.put(0, "hidden")
    runner = db.attach(stream)
    runner.poll_once()
    assert client.log == client.deadlines == [] and runner.metrics().stopped
    stream.delta("content", "answer")
    assert client.log == [("content", "answer")] and stream.finish().reasoning == ""
    assert stream.runner_joined()


def test_final_drain_precedes_content_and_seals_the_lane(db: Db) -> None:
    client = Client()
    stream = client.stream()
    runner = db.attach(stream)
    assert runner.start()
    _until(lambda: runner.metrics().polls >= 1)
    db.put(0, "late thought")
    stream.delta("content", "answer")
    stream.handle_runner_effects(_delta("after barrier"))
    assert client.writes() == [(THINK, "late thought"), ("content", "answer")]
    assert stream.runner_joined() and runner.metrics().drain_deadline_hits == 0
    assert db.attach(stream).metrics().joined  # A late runner stops at once.


def test_deadline_moves_only_on_accepted_text() -> None:
    client, free = Client(), list[bool]()

    def extend(_deadline: float) -> None:
        other = Thread(target=stream.drain_before_content, daemon=True)
        other.start()
        other.join(2)
        free.append(not other.is_alive())  # The stream lock was not held.

    stream = client.stream(extend_deadline=extend)
    stream.handle_runner_effects((fsm.ExtendSlidingWindow(1.0),))
    stream.handle_runner_effects(_delta(""))
    assert free == []
    stream.handle_runner_effects(_delta("a"))
    assert free == [True]
    refused = Client(accept=0)
    refused.stream().handle_runner_effects(_delta("b"))
    assert refused.deadlines == []


@pytest.mark.parametrize("mode", ["sink_false", "client_gone", "cancel_hard"])
def test_disconnect_under_a_live_poller(db: Db, mode: str) -> None:
    for base in range(0, 1600, 100):
        client = Client(accept=2 if mode == "sink_false" else 10_000)
        gone = (lambda c=client: len(c.writes()) >= 3) if "gone" in mode else None
        stream = client.stream(_ctx(client_gone=gone))
        runner = db.attach(stream, watermark=base, poll_s=0.001)
        canceller = Thread(target=stream.cancel_hard, daemon=True)
        assert runner.start()
        for idx in range(base, base + 6):
            db.put(idx, "x")
        if mode == "cancel_hard":
            time.sleep(base * 1e-6)  # Vary where the emission loop is hit.
            canceller.start()
        _until(lambda: runner.metrics().stopped)
        with pytest.raises(ResidentStreamError) as caught:
            stream.delta("content", "never")
        count = len(client.log)
        stream.handle_runner_effects(_delta("late"))
        assert caught.value.code == "client_disconnected" and stream.runner_joined()
        assert len(client.log) == count and ("content", "never") not in client.log
        assert mode == "cancel_hard" or len(client.writes()) == 3


def test_cancel_hard_never_waits_for_a_blocked_write(db: Db) -> None:
    entered, release, writes = Event(), Event(), list[str]()

    def write(_kind: str, value: str) -> bool:
        writes.append(value)
        entered.set()
        return release.wait(3)

    stream = AgyTurnStream(_ctx(), write, options=TurnStreamOptions(sqlite_lane=True))
    db.put(0, "first")
    db.put(1, "second")
    runner = db.attach(stream)
    assert runner.start() and entered.wait(3)
    canceller = Thread(target=stream.cancel_hard, daemon=True)
    canceller.start()
    canceller.join(1)
    assert not canceller.is_alive()
    release.set()
    with pytest.raises(ResidentStreamError):
        stream.finish()
    assert writes == ["first"] and stream.runner_joined()


@pytest.mark.parametrize("error", [BrokenPipeError(), ResidentStreamError("x", "y")])
def test_writer_errors_never_trigger_a_replay(error: Exception) -> None:
    def write(_kind: str, _value: str) -> bool:
        raise error

    expected = BackendProtocolError if isinstance(error, OSError) else type(error)
    with pytest.raises(expected):
        AgyTurnStream(_ctx(), write).delta("content", "answer")


def test_resumed_turn_skips_history_and_the_synthetic_ack(db: Db) -> None:
    client = Client()
    db.put(0, "old")

    def execute(attempt: ResumeAttempt) -> TurnResult:
        assert attempt.is_resume and attempt.anchor_idx is None
        stream = client.stream(mark_emitted=attempt.mark_emitted)
        runner = db.attach(stream)
        assert attempt.anchor_idx == 1
        runner.poll_once()
        assert client.writes() == []
        runner.begin_ack()
        db.put(1, "ack")
        runner.poll_once()
        runner.complete_ack(1, 2)
        attempt.note_post_ack_anchor(2)
        db.put(2, "new")
        assert stream.finish().reasoning == "new" and attempt.reasoning_emitted
        return _settle(attempt)

    _resumed_turn(execute)
    assert client.writes() == [(THINK, "new")]


@pytest.mark.parametrize("emitted", [True, False])
def test_mismatch_retries_only_before_emission(db: Db, emitted: bool) -> None:
    client, attempts = Client(), list[bool]()
    db.put(1, "thought")

    def execute(attempt: ResumeAttempt) -> TurnResult:
        attempts.append(attempt.is_resume)
        if not attempt.is_resume:
            return _settle(attempt)
        stream = client.stream(mark_emitted=attempt.mark_emitted)
        runner = db.attach(stream, watermark=1)
        if emitted:
            runner.poll_once()
        stream.cancel_hard("cid_mismatch")
        assert runner.stop_and_drain(allow_final_drain=False)
        raise ResumeCidMismatch("agy_resume_cid_mismatch")

    if emitted:
        with pytest.raises(ResumeStreamTainted):
            _resumed_turn(execute)
    else:
        assert _resumed_turn(execute).state == "done"
    assert attempts == ([True] if emitted else [True, False])
    assert len(client.writes()) == int(emitted)
