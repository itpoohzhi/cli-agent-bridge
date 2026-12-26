from __future__ import annotations

import io
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from subprocess import Popen
from threading import Event
from types import SimpleNamespace
from typing import cast

import pytest

from adapters import agy_runtime as rt
from adapters.agy_config import AgyConfigResolver
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig
from adapters.agy_resume_guard import ResumeCidMismatch, ResumeStreamTainted
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_resume import AgyTurnResume
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.backend_adapter import TurnContext, TurnResult
from core.stdio_resident.runtime_types import ResidentStreamError
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES

THINK = "reasoning_content"
ANSWER = ("content", "echo")
ACK = b'{"type":"result","result":"ack"}\n'
RESULT = b'{"type":"result","result":"echo"}\n'
CONTROL = b'{"type":"step_update","conversation_id":"cid"}\n'
CONNECT = sqlite3.connect


class Process:
    pid = 2**30
    stderr = None

    def __init__(self, rig: Rig) -> None:
        self.rig, self.stdin = rig, self
        read, write = os.pipe()
        self.stdout, self.out = io.FileIO(read, "r"), io.FileIO(write, "w")

    def write(self, data: bytes) -> int:
        rig = self.rig
        if b"ACK_ONLY" in data:
            rig.acks += 1
            if rig.resumed:
                rig.put(1, "ack")
            self.out.write(CONTROL + RESULT if rig.resumed else ACK)
        else:
            if rig.resumed:
                rig.put(2, "new")
            elif rig.db is None and rig.child == rig.home:
                rig.put(0, "fresh")
            if not rig.mismatch:
                self.out.write(CONTROL + (b"" if rig.hold else RESULT))
        return len(data)

    def flush(self) -> None: ...
    def close(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int:
        self.out.close()
        return 0


class Rig:
    def __init__(self, home: Path) -> None:
        self.home = self.child = home
        self.directory = home / ".gemini/antigravity-cli/conversations"
        self.path = home / "dynamic_config.json"
        self.path.write_text(
            '{"SQLITE_REASONING_ENABLED":true,"zero_canon_enabled":true,'
            '"BRIDGE_AGY_CONVERSATION_RESUME_ENABLED":true,'
            '"first_token_timeout_s":2,"ext_idle_timeout_s":5,"ext_max_timeout_s":4}'
        )
        self.fail_open = self.spawns = self.acks = 0
        self.events: list[tuple[str, str]] = []
        self.opens: list[str] = []
        self.started: list[AgyReasoningRunner] = []
        self.db: sqlite3.Connection | None = None
        self.resumed = self.mismatch = self.hold = False
        self.out: io.FileIO
        identity = SimpleNamespace(scoped_session_id="sid", ephemeral=False)
        self.ctx = TurnContext(
            "m", "high", "hi", conversation_ephemeral=False, resident_identity=identity
        )
        self.runtime = self.build()

    def build(self, resume: AgyTurnResume | None = None) -> rt.AgyRuntime:
        resolver = AgyConfigResolver(self.home, {})
        state = AgyAdapterState("test", self.home / "ns")
        return rt.AgyRuntime(state, resolver, spawn_fn=self.spawn, resume=resume)

    def put(self, idx: int, text: str) -> None:
        if self.db is None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.db = CONNECT(self.directory / "cid.db", isolation_level=None)
            self.db.executescript(
                "PRAGMA journal_mode=WAL; CREATE TABLE steps("
                "idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB)"
            )
        blob = text.encode()
        for tag in (b"\x1a", b"\xa2\x01"):
            blob = tag + bytes([len(blob)]) + blob
        self.db.execute("REPLACE INTO steps VALUES(?,15,3,?)", (idx, blob))

    def spawn(self, argv: list[str], **kwargs: object) -> Popen[bytes]:
        self.spawns += 1
        self.resumed = "--conversation" in argv
        self.child = Path(cast(dict[str, str], kwargs["env"])["HOME"])
        assert self.child.is_dir()
        proc = Process(self)
        self.out = proc.out
        return cast(Popen[bytes], cast(object, proc))

    def write(self, kind: str, text: str) -> bool:
        self.events.append((kind, text))
        if self.mismatch:
            self.out.write(b'{"type":"init","conversation_id":"other"}\n')
        return True

    def turn(self) -> TurnResult:
        return self.runtime.execute_turn(self.ctx, self.write)

    def resume(self, *, chunks: bool = False) -> None:
        self.ctx = replace(self.ctx, emulate_tools=True)
        assert self.turn().text == "echo"
        self.events, self.opens = [], []
        tail = "x" * (HARD_FRAME_CLAMP_BYTES if chunks else 1)
        prompt = f"hi\n\n[assistant]\necho\n\n[user]\n{tail}"
        self.ctx = replace(self.ctx, prompt=prompt)

    def health(self) -> dict[str, object]:
        return self.runtime.health_snapshot(draining=False)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    home = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGY_REAL_HOME", raising=False)
    monkeypatch.delenv("AGY_SQLITE_REASONING_ENABLED", raising=False)
    monkeypatch.setattr(rt, "apply_agy_egress_env", lambda env, **kw: env)
    monkeypatch.setattr(os, "killpg", lambda *_: None)
    bench = Rig(home)
    monkeypatch.setenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", str(bench.path))
    start = AgyReasoningRunner.start

    def track(runner: AgyReasoningRunner) -> bool:
        bench.started.append(runner)
        return start(runner)

    def connect(path: str, **kwargs: object) -> sqlite3.Connection:
        bench.opens.append(path)
        if len(bench.opens) == bench.fail_open:
            raise sqlite3.OperationalError
        return CONNECT(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(AgyReasoningRunner, "start", track)
    try:
        yield bench
        assert all(r.metrics().joined for r in bench.started)
    finally:
        bench.runtime.shutdown()
        if bench.db:
            bench.db.close()


@pytest.mark.parametrize("extra", [0, HARD_FRAME_CLAMP_BYTES])
def test_fresh_wal_before_content(rig: Rig, extra: int) -> None:
    rig.ctx = replace(rig.ctx, prompt=rig.ctx.prompt + "x" * extra)
    result = rig.turn()
    assert not rig.resumed and rig.acks == int(bool(extra))
    if extra:
        assert not rig.started and not rig.opens
        assert rig.events == [ANSWER] and not result.reasoning and result.text == "echo"
        return
    assert rig.started
    assert rig.events == [(THINK, "fresh"), ANSWER]
    assert (result.reasoning, result.text) == ("fresh", "echo")
    assert rig.opens and all(path.endswith("?mode=ro") for path in rig.opens)
    rig.opens.clear()
    assert rig.health()["sqlite_reasoning_mode"] == "live"
    assert not rig.opens


@pytest.mark.parametrize("case", ["veto", "foreign", "ephemeral", "zc"])
def test_no_sqlite_reads(rig: Rig, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    if case == "veto":
        monkeypatch.setenv("AGY_SQLITE_REASONING_ENABLED", "0")
    elif case == "foreign":
        rig.put(0, "foreign")
    elif case == "ephemeral":
        rig.ctx = replace(rig.ctx, conversation_ephemeral=True)
    else:
        auth = rig.home / AGY_ZC_AUTH_RELPATHS[0]
        auth.parent.mkdir()
        auth.write_text("{}")
        rig.ctx.resident_identity.review_profile = "Zero-Canon"
    result = rig.turn()
    assert not result.reasoning and rig.events == [ANSWER] and not rig.opens
    assert not rig.started
    if case == "zc":
        assert result.zero_canon_clean_home and not rig.child.exists()
    if case == "veto":
        assert rig.health()["sqlite_reasoning_mode"] == "off"


@pytest.mark.parametrize("injected", [True, False])
def test_resume_ack_reanchors_before_last_write(rig: Rig, injected: bool) -> None:
    if injected:
        rig.runtime.shutdown()
        rig.runtime = rig.build(AgyTurnResume(enabled=lambda: True))
    rig.resume(chunks=True)
    result = rig.turn()
    assert rig.resumed and rig.acks > 0
    assert rig.events == [(THINK, "new"), ANSWER] and result.reasoning == "new"


def test_resume_mismatch_after_sqlite_write_never_replays(rig: Rig) -> None:
    rig.resume()
    rig.mismatch = True
    with pytest.raises(ResumeStreamTainted) as exc:
        rig.turn()
    assert isinstance(exc.value.__cause__, ResumeCidMismatch)
    assert rig.events == [(THINK, "new")] and rig.spawns == 2
    assert rig.started[-1].metrics().joined


def test_veto_blocks_resume_anchor(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.resume(chunks=True)
    monkeypatch.setenv("AGY_SQLITE_REASONING_ENABLED", "0")
    assert rig.turn().text == "echo"
    assert rig.resumed and not rig.opens and rig.events == [ANSWER]


def test_breaker_health(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    config = partial(RunnerConfig, breaker_failure_limit=1)
    monkeypatch.setattr(rt, "RunnerConfig", config)
    put = rig.put

    def incompatible(idx: int, text: str) -> None:
        put(idx, text)
        assert rig.db
        rig.db.execute("DROP TABLE steps")

    monkeypatch.setattr(rig, "put", incompatible)
    assert rig.turn().text == "echo"
    assert rig.health()["sqlite_breaker_state"] == "open"
    assert rig.health()["sqlite_reasoning_mode"] == "breaker_open"


def test_drain_deadline_health(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    config = partial(RunnerConfig, final_drain_budget_s=0)
    monkeypatch.setattr(rt, "RunnerConfig", config)
    assert rig.turn().text == "echo"
    assert rig.health()["sqlite_drain_deadline_count"] == 1


@pytest.mark.parametrize("fail_at", [1, 2])
def test_anchor_failure_disables_entire_attempt(rig: Rig, fail_at: int) -> None:
    rig.resume(chunks=True)
    rig.fail_open = fail_at
    assert rig.turn().text == "echo" and rig.resumed
    assert len(rig.opens) == fail_at and rig.events == [ANSWER]


def test_select_extension(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.hold = True
    poll, polled = AgyReasoningRunner.poll_once, Event()
    waits: list[float] = []

    def tick(runner: AgyReasoningRunner) -> float:
        delay = poll(runner)
        polled.set()
        return delay

    def select(read: list[object], w: object, e: object, wait: float) -> tuple[object]:
        waits.append(wait)
        if len(waits) == 2:
            assert polled.wait(1)
            return ([],)
        if len(waits) == 3:
            rig.out.write(RESULT)
        return (read,)

    monkeypatch.setattr(AgyReasoningRunner, "poll_once", tick)
    monkeypatch.setattr(rt.select, "select", select)
    assert rig.turn().reasoning == "fresh"
    assert waits[0] <= 2 < waits[2] <= 4


def test_sqlite_disconnect_joins_before_return(rig: Rig) -> None:
    with pytest.raises(ResidentStreamError, match="client_disconnected"):
        rig.runtime.execute_turn(rig.ctx, lambda *_: False)
    assert rig.started[-1].metrics().joined
