from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import is_dataclass
from pathlib import Path
from subprocess import Popen
from time import monotonic
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from adapters import agy_resume_config_io
from adapters.agy_config import AgyConfigResolver, AgyConfigSnapshot
from adapters.agy_reasoning_runner import RunnerConfig
from adapters.agy_runtime import AgyRuntime, _Delivery
from adapters.agy_sqlite_ro import (
    SqliteReadHooks,
    SqliteReadStatus,
    SqliteSnapshot,
    read_sqlite_snapshot,
)
from adapters.agy_state import AgyAdapterState
from adapters.agy_turn_delivery import TurnRunner, _read_anchor
from adapters.agy_turn_resume import ResumeRequest
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from core import agy_reasoning_proto
from core.agy_reasoning_fsm import EmitReasoningDelta, ExtendSlidingWindow
from core.agy_reasoning_proto import ProtoExtractStatus, extract_step_reasoning_text
from core.backend_adapter import BackendProtocolError, TurnContext
from core.stdio_resident.runtime_types import ResidentStreamError


@pytest.mark.parametrize("format_code", ("B", "b"))
def test_proto_rejects_noncontiguous_malformed_payload(format_code: str) -> None:
    # Signed bytes also exercise the contiguity guard before casting to "B".
    view = memoryview(b"\xa2\x01\x03\x1a\x01x").cast(format_code)[::2]
    assert extract_step_reasoning_text(view).status is ProtoExtractStatus.MALFORMED


def test_proto_rejects_varint_above_uint64() -> None:
    raw = b"\x08" + b"\x80" * 9 + b"\x02"
    assert extract_step_reasoning_text(raw).status is ProtoExtractStatus.MALFORMED


def test_sqlite_rejects_existing_nested_db(tmp_path: Path) -> None:
    conv = tmp_path.resolve() / "conv"
    sub = conv / "nested"
    sub.mkdir(parents=True)
    db = sub / "evil.db"
    db.write_bytes(b"")
    snapshot = read_sqlite_snapshot(db, conv_dir=conv)
    assert snapshot.status is SqliteReadStatus.UNSAFE_PATH


def test_sqlite_rejects_text_step_payload(tmp_path: Path) -> None:
    conv = tmp_path.resolve() / "conv"
    conv.mkdir()
    db = conv / "cid.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload)"
        )
        conn.execute(
            "INSERT INTO steps VALUES (?, ?, ?, ?)", (0, 15, 8, "text-not-blob")
        )
    snapshot = read_sqlite_snapshot(db, conv_dir=conv)
    assert snapshot.status is SqliteReadStatus.INCOMPATIBLE
    assert snapshot.reason == "invalid_step"


def test_read_anchor_standalone_missing_config_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.delenv("AGY_BRIDGE_DYNAMIC_CONFIG_PATH", raising=False)
    monkeypatch.setenv("AGY_SQLITE_REASONING_ENABLED", "1")
    missing_path = directory / ".dsh/bridges/agy-bridge/dynamic_config.json"
    cid, max_idx = "cid", 4
    with closing(sqlite3.connect(directory / f"{cid}.db")) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute(
            "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB)"
        )
        writer.executemany(
            "INSERT INTO steps VALUES (?, 15, 3, x'')", ((0,), (max_idx,))
        )
        writer.commit()

        assert _read_anchor(cid, directory) == max_idx + 1
        assert _read_anchor(cid, directory, config_path=missing_path) is None
        assert _read_anchor(cid, directory, deadline_s=monotonic() + 60) is None


def test_resume_config_hashes_complete_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "agy.json"
    raw = b'{"example": true}\n'
    config.write_bytes(raw)
    monkeypatch.setattr(
        agy_resume_config_io,
        "select_agy_config_path",
        lambda *, allow_legacy_hub: (str(config), "agy_dynamic_config"),
    )
    expected = hashlib.sha256(raw).hexdigest()
    assert agy_resume_config_io.agy_resume_config_sha256() == expected


def test_resume_v2_sha256_reads_config_when_raw_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agy_resume_config_io, "_read_config", lambda: None)
    assert agy_resume_config_io.agy_resume_config_v2_sha256() == ""

    raw = b'{"a":1,"SQLITE_REASONING_ENABLED":true}'
    monkeypatch.setattr(agy_resume_config_io, "_read_config", lambda: raw)
    digest = agy_resume_config_io.agy_resume_config_v2_sha256()
    assert digest.startswith("v2:")
    assert digest == agy_resume_config_io.agy_resume_config_v2_sha256(b'{"a":1}')


def test_resume_attempt_preserves_dataclass_context() -> None:
    ctx = TurnContext("m", "e", "p", conversation_id="cid-1")
    request = ResumeRequest(ctx, "p", ".", False)
    attempt = request.attempt("cold", None, cid="cid-1", delta="d")
    assert is_dataclass(attempt.ctx) and isinstance(attempt.ctx, TurnContext)


def test_post_ack_anchor_increases_monotonically() -> None:
    request = ResumeRequest(TurnContext("m", "e", "p"), "p", ".", False)
    attempt = request.attempt("cold", None)
    assert attempt.anchor_idx is None
    attempt.note_post_ack_anchor(5)
    assert attempt.anchor_idx == 5
    attempt.note_post_ack_anchor(3)
    assert attempt.anchor_idx == 5
    attempt.note_post_ack_anchor(8)
    assert attempt.anchor_idx == 8


def test_tool_calls_drain_only_when_nonempty() -> None:
    activity: list[str] = []
    ctx = TurnContext("m", "e", "p", emulate_tools=True, on_activity=activity.append)
    stream = AgyTurnStream(ctx, None, options=TurnStreamOptions(sqlite_lane=True))
    call = {"id": "call_1", "function": {"name": "run", "arguments": "{}"}}
    with patch.object(
        stream, "drain_before_content", wraps=stream.drain_before_content
    ) as drain:
        stream.tool_calls([])
        drain.assert_not_called()
        assert activity == []
        stream.handle_runner_effects((EmitReasoningDelta(0, "before", 0, True),))
        assert activity == ["reasoning_content"]

        stream.tool_calls([call])
        drain.assert_called_once_with()
        assert activity == ["reasoning_content", "tool_calls"]
        stream.handle_runner_effects((EmitReasoningDelta(1, "after", 0, False),))
        assert activity == ["reasoning_content", "tool_calls"]

    assert [entry.function.name for entry in stream.finish().tool_calls] == ["run"]


def test_sqlite_cancel_inside_proto_walk_discards_snapshot(tmp_path: Path) -> None:
    conv = tmp_path.resolve()
    db = conv / "cid.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INT, status INT, step_payload BLOB)"
        )
        conn.execute("INSERT INTO steps VALUES (0, 15, 8, ?)", (b"\x08\x01" * 65,))

    def cancelled_in_walk() -> bool:
        # Outer checks stay False, otherwise they would mask the extractor status.
        return sys._getframe(1).f_code.co_filename == agy_reasoning_proto.__file__

    hooks = SqliteReadHooks(is_cancelled=cancelled_in_walk)
    snapshot = read_sqlite_snapshot(db, conv_dir=conv, hooks=hooks)
    assert snapshot == SqliteSnapshot(SqliteReadStatus.CANCELLED, (), "cancelled")


def test_only_useful_chunks_slide_stdout_deadline(tmp_path: Path) -> None:
    now = [100.0]
    state = AgyAdapterState("edges", tmp_path / "ns")
    resolver = AgyConfigResolver(tmp_path, {})
    runtime = AgyRuntime(state, resolver, clock=lambda: now[0])
    snap = AgyConfigSnapshot(1, tmp_path / "agy.json", None, first_token_timeout_s=10)
    request = ResumeRequest(TurnContext("m", "e", "p"), "p", ".", False)
    delivery = _Delivery(request.attempt("cold", None), snap, None, None)
    read, write = os.pipe()
    with io.FileIO(read) as stdout, io.FileIO(write, "w") as feed:
        process = cast("Popen[bytes]", cast("object", SimpleNamespace(stdout=stdout)))
        lines = runtime._lines(process, delivery)
        for useful, line in (
            (False, "not-json"),
            (False, '{"type":"step_update","conversation_id":"cid"}'),
            (True, '{"text":"answer"}'),
            (True, '{"reasoning":"thought"}'),
            (True, '{"tool_calls":[{"id":"c","name":"run"}]}'),
        ):
            before = delivery.deadline
            now[0] += 1
            feed.write(f"{line}\n".encode())
            assert next(lines) == line
            if useful:
                assert delivery.deadline == now[0] + snap.ext_idle_timeout_s
            elif before == float("-inf"):
                assert delivery.deadline == now[0] + snap.first_token_timeout_s
            else:
                assert delivery.deadline == before
    runtime.shutdown()


def test_build_command_prefers_target_model_over_model(tmp_path: Path) -> None:
    state = AgyAdapterState("edges", tmp_path / "ns")
    runtime = AgyRuntime(state, AgyConfigResolver(tmp_path, {}))
    snap = AgyConfigSnapshot(1, tmp_path / "agy.json", None)

    target_ctx = TurnContext("base-m", "off", "p", target_model="tgt-m")
    fallback_ctx = TurnContext("base-m", "off", "p", target_model="")
    target_argv = runtime.build_command(target_ctx, snap)
    fallback_argv = runtime.build_command(fallback_ctx, snap)
    runtime.shutdown()

    assert target_argv[target_argv.index("--model") + 1] == "tgt-m"
    assert "base-m" not in target_argv
    assert fallback_argv[fallback_argv.index("--model") + 1] == "base-m"


@pytest.mark.parametrize("allow_final_drain", (True, False))
def test_turn_runner_stop_and_drain_returns_true_without_timeout(
    allow_final_drain: bool,
) -> None:
    runner = TurnRunner(RunnerConfig(), on_effects=lambda _effects: None)
    assert runner.stop_and_drain(allow_final_drain=allow_final_drain) is True

    runner.timed_out = True
    if allow_final_drain:
        with pytest.raises(BackendProtocolError) as timeout:
            runner.stop_and_drain(allow_final_drain=allow_final_drain)
        assert timeout.value.reason == "agy_sqlite_join_timeout"
    else:
        assert runner.stop_and_drain(allow_final_drain=False) is False
        with patch.object(runner, "_is_cancelled", return_value=True):
            with pytest.raises(ResidentStreamError) as disconnect:
                runner.stop_and_drain(allow_final_drain=False)
        assert disconnect.value.code == "client_disconnected"


def test_sqlite_lane_early_returns_leave_no_output() -> None:
    activity: list[str] = []
    log: list[tuple[str, str]] = []
    ctx = TurnContext("m", "e", "p", on_activity=activity.append)
    stream = AgyTurnStream(
        ctx,
        lambda kind, value: log.append((kind, value)),
        options=TurnStreamOptions(sqlite_lane=True),
    )
    with patch.object(stream, "drain_before_content") as drain:
        stream.delta("content", "")
        drain.assert_not_called()
    assert activity == [] and log == []

    stream.delta("reasoning_content", "stdout-drop")
    assert activity == ["reasoning_content"] and log == []
    result = stream.finish()
    assert (result.text, result.reasoning) == ("", "")


def test_runner_effects_are_ignored_without_sqlite_lane() -> None:
    log: list[tuple[str, str]] = []
    deadlines: list[float] = []
    options = TurnStreamOptions(sqlite_lane=False, extend_deadline=deadlines.append)
    stream = AgyTurnStream(
        TurnContext("m", "e", "p"),
        lambda kind, value: log.append((kind, value)),
        options=options,
    )
    stream.handle_runner_effects(
        (EmitReasoningDelta(0, "ignored", 0, True), ExtendSlidingWindow(5.0))
    )
    assert log == [] and deadlines == []
    assert stream.finish().reasoning == ""
