from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import is_dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from adapters import agy_resume_config_io
from adapters.agy_sqlite_ro import SqliteReadStatus, read_sqlite_snapshot
from adapters.agy_turn_resume import ResumeRequest
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from core.agy_reasoning_fsm import EmitReasoningDelta
from core.agy_reasoning_proto import ProtoExtractStatus, extract_step_reasoning_text
from core.backend_adapter import TurnContext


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
