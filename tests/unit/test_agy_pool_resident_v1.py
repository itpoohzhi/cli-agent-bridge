from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from adapters.agy_sqlite_ro import MaxIdxResult, SqliteReadStatus
from adapters.stdio_drivers.agy_pool_reap import ReapTarget, reap_slot
from adapters.stdio_drivers.agy_pool_reasoning import (
    PoolReasoningLane,
    SlotReasoningState,
    prepare_warm_turn,
)
from adapters.stdio_drivers.agy_stream_driver import (
    AgyStreamJsonDriver,
    PoolDeps,
    ResidentAgyPool,
)
from core.agy_reasoning_fsm import EmitReasoningDelta
from core.agy_resident_home import AGY_ZC_AUTH_RELPATHS, ResidentHomeStore

CID = "cid-1"
T1 = "Previously delivered reasoning block for turn one"
LOGGER = "adapters.stdio_drivers.agy_pool_eligibility"


def _enabled() -> Mock:
    return Mock(return_value=SimpleNamespace(enabled=True))


def _insert(home: Path, idx: int) -> Path:
    db = home / ".gemini/antigravity-cli/conversations/cid-1.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, "
            "step_type INTEGER, status INTEGER, step_payload BLOB)"
        )
        conn.execute("INSERT INTO steps VALUES (?, 0, 0, ?)", (idx, b""))
        conn.commit()
    finally:
        conn.close()
    db.chmod(0o600)
    return db


def _emit(lane: PoolReasoningLane, idx: int, text: str, generation: int) -> None:
    effect = EmitReasoningDelta(idx, text, generation, is_first_commit=True)
    cast(Any, lane)._handle_effects([effect])


def _cold(home: Path, *, missing: bool = False) -> SlotReasoningState:
    conv_dir = home / ".gemini" / "antigravity-cli" / "conversations"
    conv_dir.mkdir(parents=True, exist_ok=True)
    state = SlotReasoningState(home_dir=home)
    maximum = Mock(return_value=MaxIdxResult(SqliteReadStatus.MISSING, None))
    lane = PoolReasoningLane(
        state, epoch=1, on_emit=Mock(), policy_eval=_enabled(),
        max_idx_fn=maximum if missing else None,
    )
    try:
        lane.observe_control_line("", {"type": "init", "conversation_id": CID})
        assert lane.cid == CID
        if not missing:
            _insert(home, 0)
            _emit(lane, 0, T1, 1)
    finally:
        lane.drain_and_close(allow_final_drain=False)
    assert lane.joined
    lane.record_turn_outcome(clean_terminal=True)
    return state


@contextmanager
def _warm(state: SlotReasoningState) -> Iterator[tuple[PoolReasoningLane, list[str]]]:
    prep = prepare_warm_turn(state, 2, policy_eval=_enabled())
    assert prep.allowed and prep.lane_enabled and not prep.retire_slot
    assert prep.floor is not None
    assert (prep.floor.start_idx, prep.floor.generation) == (1, 2)
    emitted: list[str] = []
    lane = PoolReasoningLane(
        state, epoch=2, on_emit=emitted.append, policy_eval=_enabled(),
        warm_floor=prep.floor,
    )
    try:
        assert lane.start_warm()
        yield lane, emitted
    finally:
        lane.drain_and_close(allow_final_drain=False)


def test_cold_and_warm_resume_floor_zero_stale_bytes(tmp_path: Path) -> None:
    state = _cold(tmp_path)
    assert state.t1_final_max_idx == 0
    db = tmp_path / ".gemini/antigravity-cli/conversations/cid-1.db"
    stat = db.stat()
    assert state.db_identity == (stat.st_dev, stat.st_ino)
    assert T1 in state.t1_delivered_texts
    with _warm(state) as (lane, emitted):
        _emit(lane, 1, "T2 thinking step", 2)
        assert emitted == ["T2 thinking step"]
        previous_turn_reasoning_bytes = sum(
            len(text.encode()) for text in emitted if text in state.t1_delivered_texts
        )
        assert previous_turn_reasoning_bytes == 0
        assert not lane.retire_required


@dataclass
class _FakeTransport:
    frames: list[bytes]
    lines: Iterator[bytes]
    terminated: int = 0
    pid: int = 123
    pgid: int = 123
    def rss_mb(self) -> int: return 1
    def alive(self) -> bool: return self.terminated == 0
    def write_frame(self, frame: bytes, **_kw: object) -> None: self.frames.append(frame)
    def iter_chunks(self, _timeout_s: float, **_kw: object) -> Iterator[bytes]: return self.lines
    def terminate_group(self, _timeout_s: float) -> bool:
        self.terminated += 1
        return True
    def close(self) -> None: pass


def _respawn_deps(root: Path, created: list[_FakeTransport], maximum: Mock) -> PoolDeps:
    source_home = root / "source"
    auth = source_home / AGY_ZC_AUTH_RELPATHS[0]
    auth.parent.mkdir(parents=True, exist_ok=True)
    auth.write_text("{}", encoding="utf-8")

    def factory(*_args: object, **_kwargs: object) -> _FakeTransport:
        lines = (
            b'{"type":"init","conversation_id":"cid-1"}\n',
            b'{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"ok"}}\n',
            b'{"event":"result","result":{"status":"ok","response":"ok"}}\n',
        )
        worker = _FakeTransport([], iter(lines))
        created.append(worker)
        return worker

    return PoolDeps(
        transport_factory=cast(Any, factory), source_home=source_home,
        free_mem_fn=lambda: 75, total_mem_fn=lambda: 65536,
        reasoning_policy_eval=_enabled(), max_idx_fn=maximum,
    )


def _assert_respawn(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    module = "test_agy_pool_logging_r2"
    helpers = import_module(f"{__package__}.{module}" if __package__ else module)
    case: SimpleNamespace = helpers.pool_case(conversation_id="chat-1", scoped=True)
    ctx = case.ctx
    maximum = Mock(return_value=MaxIdxResult(SqliteReadStatus.OK, 0))
    created: list[_FakeTransport] = []
    pool = ResidentAgyPool(str(root / "agy"), ResidentHomeStore(root / "homes"), policy=case.policy, deps=_respawn_deps(root, created, maximum))
    caplog.set_level(logging.INFO, logger="adapters.stdio_drivers.agy_pool_eligibility")
    try:
        pool.execute_if_eligible(ctx, None)
        assert len(created) == 1 and len(created[0].frames) == 1
        maximum.return_value = MaxIdxResult(SqliteReadStatus.OK, 1)
        caplog.clear()
        warm = replace(ctx, prompt=ctx.prompt + "\n\n[assistant]\nok\n\n[user]\nnext")
        pool.execute_if_eligible(warm, None)
        assert len(created) == 2
        assert len(created[0].frames) == 1
        assert created[0].terminated == 1
        assert len(created[1].frames) == 1
        assert any(
            "retire_respawn" in r.getMessage()
            and "reason=late_commit_detected" in r.getMessage()
            for r in caplog.records
        )
    finally:
        pool.shutdown()


def test_late_commit_between_t1_drain_and_t2_prewrite_retires_slot(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(AgyStreamJsonDriver, "build_env", lambda _s, e: dict(e))
    state = _cold(tmp_path)
    assert state.t1_final_max_idx == 0
    _insert(tmp_path, 1)
    prep = prepare_warm_turn(state, 2, policy_eval=_enabled())
    assert not prep.allowed and not prep.lane_enabled and prep.retire_slot
    assert prep.reason == "late_commit_detected"
    assert state.lane_poisoned
    _assert_respawn(tmp_path, caplog)


@pytest.mark.parametrize("live_reader", [False, True])
def test_unjoined_t1_reader_blocks_warm_reuse(tmp_path: Path, live_reader: bool) -> None:
    state = _cold(tmp_path)
    state.t1_reader_joined = live_reader
    if live_reader:
        reader = Mock(is_finalized=False)
        reader.is_reader_alive.return_value = True
        state.active_readers.append(reader)
    prep = prepare_warm_turn(state, 2, policy_eval=_enabled())
    assert not prep.allowed and prep.retire_slot
    assert prep.reason == "prev_reader_unjoined"


@pytest.mark.parametrize("case", ["prefix", "generation", "index", "cid"])
def test_duplicate_t1_prefix_guard_and_stale_epoch_or_cid(tmp_path: Path, case: str) -> None:
    state = _cold(tmp_path)
    state.t1_delivered_texts = frozenset({T1})
    with _warm(state) as (lane, emitted):
        if case == "prefix":
            _emit(lane, 1, "Previously delivered reasoning", 2)
            assert lane.late_commit_detected
        elif case == "generation":
            _emit(lane, 1, "Valid new reasoning", 1)
        elif case == "index":
            _emit(lane, 0, "Old index reasoning", 2)
        else:
            lane.observe_control_line("", {"type": "init", "conversation_id": "cid-other"})
            assert state.lane_poisoned
        assert lane.retire_required
        assert emitted == []


def test_short_common_word_does_not_trip_late_commit_guard(tmp_path: Path) -> None:
    state = _cold(tmp_path)
    state.t1_delivered_texts = frozenset({"Thinking about the problem carefully"})
    with _warm(state) as (lane, emitted):
        _emit(lane, 1, "Thinking", 2)
        assert emitted == ["Thinking"]
        assert not lane.late_commit_detected and not lane.retire_required


def _target(home: Path, readers: tuple[Mock, ...], done: Mock, terminate: Mock) -> ReapTarget:
    home.mkdir()
    remove = Mock(side_effect=lambda *_a, **_kw: home.rmdir())
    store = Mock(remove=remove, remove_home=remove, remove_slot_home=remove)
    return ReapTarget(12345, home, Lock(), terminate, readers, store, 0.01, done)


def test_reap_locked_false_never_terminates_or_removes_home(tmp_path: Path) -> None:
    done, terminate = Mock(), Mock(return_value=True)
    target = _target(tmp_path / "home", (), done, terminate)
    with target.emit_lock:
        proof = reap_slot(target)
        assert not proof.emit_lock_acquired and not proof.can_remove_home
        terminate.assert_not_called()
        assert target.home_dir.exists()
        done.assert_not_called()


def test_reap_alive_reader_defers_home_removal(tmp_path: Path) -> None:
    release, completed = Event(), Event()
    reader = Mock(is_finalized=False, bound_cid=CID)
    reader.is_reader_alive.side_effect = lambda: not release.is_set()
    reader.join_blocking.side_effect = lambda: release.wait(5)

    def finalize() -> bool:
        reader.is_finalized = release.is_set()
        return bool(reader.is_finalized)

    reader.finalize_exited.side_effect = finalize
    done = Mock(side_effect=lambda _ok: completed.set())
    target = _target(tmp_path / "home", (reader,), done, Mock(return_value=True))
    try:
        proof = reap_slot(target)
        assert proof.pgid_exited and not proof.readers_finalized
        assert not proof.can_remove_home and target.home_dir.exists()
        done.assert_not_called()
    finally:
        release.set()
    assert completed.wait(3)
    assert reader.is_finalized and not target.home_dir.exists()
    done.assert_called_once_with(True)


def test_missing_db_with_empty_delivery_does_not_poison_cold_slot(tmp_path: Path) -> None:
    state = _cold(tmp_path, missing=True)
    assert not state.lane_poisoned
    assert state.cid == ""
