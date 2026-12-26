from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from adapters import agy_cid_binding as cid
from adapters import agy_resume_config_io as resume
from adapters import agy_sqlite_ro as ro
from adapters.agy_config import AGY_DYNAMIC_CONFIG_ENV, AgyConfigResolver
from adapters.agy_reasoning_runner import (
    AgyReasoningRunner,
    RunnerConfig,
    evaluate_sqlite_reasoning_policy,
)
from adapters.agy_runtime import AgyRuntime
from adapters.agy_state import AgyAdapterState
from core import agy_reasoning_flags as flags
from core import agy_reasoning_fsm as fsm
from core.agy_reasoning_proto import ProtoExtractStatus as Status
from core.agy_reasoning_proto import extract_step_reasoning_text
from core.backend_adapter import TurnContext


@pytest.mark.parametrize(
    "view",
    [
        memoryview(b"\xa2\x01\x03\x1a\x01x").cast("b"),
        memoryview(bytearray(b"\xa2\x01\x03\x1a\x01x")).cast("B", (1, 6)),
    ],
    ids=["signed-byte", "two-dimensional"],
)
def test_proto_normalizes_contiguous_views(view: memoryview) -> None:
    result = extract_step_reasoning_text(view)
    assert (result.status, result.text) == (Status.OK, "x")


def test_proto_rejects_field_zero() -> None:
    assert extract_step_reasoning_text(b"\x00\x01").status is Status.MALFORMED


def test_proto_skips_fixed32_before_reasoning() -> None:
    blob = b"\x0d\x01\x02\x03\x04\xa2\x01\x04\x1a\x02ok"
    result = extract_step_reasoning_text(blob)
    assert (result.status, result.text) == (Status.OK, "ok")


def test_proto_validates_limit_even_for_empty_input() -> None:
    with pytest.raises(ValueError, match="max_blob_bytes"):
        extract_step_reasoning_text(b"", max_blob_bytes=0)


def test_anchor_requires_initialization_and_survives_reinitialization() -> None:
    idle = fsm.ReasoningFsmState()
    anchor = fsm.BindAnchor(7, 2, "native_control_frame")
    assert fsm.step_reasoning_fsm(idle, anchor) == (idle, ())
    initialized, _ = fsm.step_reasoning_fsm(idle, fsm.InitializeTurn(True))
    armed, _ = fsm.step_reasoning_fsm(initialized, anchor)
    assert (armed.phase, armed.generation) == (fsm.FsmPhase.ARMED, 7)
    assert fsm.step_reasoning_fsm(armed, fsm.InitializeTurn(True)) == (armed, ())
    assert fsm.step_reasoning_fsm(armed, fsm.InitializeTurn(False)) == (armed, ())


def test_second_snapshot_stops_when_turn_cap_drops_to_emitted_bytes() -> None:
    state, _ = fsm.step_reasoning_fsm(fsm.ReasoningFsmState(), fsm.InitializeTurn(True))
    state, _ = fsm.step_reasoning_fsm(state, fsm.BindAnchor(1, 0, "pre_spawn_resume"))
    first = fsm.ApplySnapshot(1, (fsm.StepDelta(0, 8, "xy", 2),), 1.0)
    state, _ = fsm.step_reasoning_fsm(state, first, fsm.FsmConfig(max_turn_bytes=3))
    assert (state.phase, state.total_emitted_bytes) == (fsm.FsmPhase.STREAMING, 2)

    second = fsm.ApplySnapshot(1, (), 2.0)
    stopped, effects = fsm.step_reasoning_fsm(
        state, second, fsm.FsmConfig(max_turn_bytes=2)
    )
    assert stopped.phase is fsm.FsmPhase.DRAINED
    assert effects == (fsm.StopPollingEffect("turn_cap_reached"),)


def _steps_db(root: Path, *rows: tuple[int | str, int, bytes]) -> Path:
    db = root.resolve() / "cid.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE steps(idx, step_type, status, step_payload)")
        conn.executemany("INSERT INTO steps VALUES (?, 15, ?, ?)", rows)
    return db


def test_cancelled_snapshot_precedes_opening_missing_db(tmp_path: Path) -> None:
    hooks = ro.SqliteReadHooks(is_cancelled=lambda: True)
    snapshot = ro.read_sqlite_snapshot(tmp_path.resolve() / "missing.db", hooks=hooks)
    assert snapshot == ro.SqliteSnapshot(ro.SqliteReadStatus.CANCELLED, (), "cancelled")


def test_snapshot_rejects_invalid_paths(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    parent = root / "f"
    parent.touch()
    for path in (
        Path("cid.db"),
        root / ".." / "cid.db",
        root / "cid.txt",
        parent / "cid.db",
    ):
        snapshot = ro.read_sqlite_snapshot(path)
        assert snapshot.status is ro.SqliteReadStatus.UNSAFE_PATH, path


def test_non_sqlite_file_is_incompatible(tmp_path: Path) -> None:
    db = tmp_path.resolve() / "cid.db"
    db.write_bytes(b"not-a-db")
    assert ro.read_sqlite_snapshot(db).status is ro.SqliteReadStatus.INCOMPATIBLE


def test_bad_step_index_invalidates_entire_snapshot(tmp_path: Path) -> None:
    db = _steps_db(tmp_path, (0, 3, b""), ("bad", 8, b""))
    expected = ro.SqliteSnapshot(ro.SqliteReadStatus.INCOMPATIBLE, (), "invalid_step")
    assert ro.read_sqlite_snapshot(db) == expected


def test_only_final_step_replaces_incomplete_utf8_tail(tmp_path: Path) -> None:
    blob = b"\xa2\x01\x04\x1a\x02a\xc3"
    db = _steps_db(tmp_path, (0, 8, blob), (1, 3, blob))
    snapshot = ro.read_sqlite_snapshot(db)
    assert snapshot.status is ro.SqliteReadStatus.OK
    assert [(r.status, r.text, r.text_byte_len) for r in snapshot.rows] == [
        (8, "a", 1),
        (3, "a\ufffd", 4),
    ]


def test_zero_row_limit_is_invalid(tmp_path: Path) -> None:
    config = ro.SqliteReadConfig(max_rows=0)
    snapshot = ro.read_sqlite_snapshot(_steps_db(tmp_path), config=config)
    assert snapshot == ro.SqliteSnapshot(
        ro.SqliteReadStatus.ERROR, (), "invalid_limits"
    )


def test_empty_table_has_no_high_water_mark(tmp_path: Path) -> None:
    result = ro.read_sqlite_max_idx(_steps_db(tmp_path))
    assert result == ro.MaxIdxResult(ro.SqliteReadStatus.OK, -1)


def test_text_max_idx_is_incompatible(tmp_path: Path) -> None:
    result = ro.read_sqlite_max_idx(_steps_db(tmp_path, ("abc", 3, b"")))
    assert result == ro.MaxIdxResult(
        ro.SqliteReadStatus.INCOMPATIBLE, None, "invalid_idx"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "chunk", "conversation_id": "cid"},
        {"type": "init", "event": "step_update", "conversation_id": "cid"},
    ],
)
def test_untrusted_control_envelope(payload: dict[str, str]) -> None:
    assert cid._control_frame(payload, payload["type"]) is False
    assert cid.extract_trusted_control_cid(payload) is None


def test_nested_cid_requires_control_result() -> None:
    result = {"type": "chunk", "conversation_id": "cid"}
    assert cid._control_frame(result, "init") is False
    assert cid.extract_trusted_control_cid({"type": "init", "result": result}) is None


def test_explicit_directory_without_child_home(tmp_path: Path) -> None:
    explicit = tmp_path / "conversations"
    directory = cid.resolve_conversations_dir(
        {}, is_zero_canon=False, explicit_conv_dir=explicit
    )
    assert directory == explicit


def test_unsafe_conversation_directories(tmp_path: Path) -> None:
    assert cid._safe_directory(None) is False
    assert cid._safe_directory(Path(".")) is False
    assert cid._safe_directory(tmp_path.resolve() / "..") is False


@pytest.mark.parametrize(
    ("name", "ephemeral", "expected"),
    [
        ("cid", True, cid.NamespaceAdmissionStatus.EPHEMERAL_OFF),
        ("../cid", False, cid.NamespaceAdmissionStatus.INVALID_CID),
    ],
)
def test_refused_binding_has_no_lease(
    tmp_path: Path, name: str, ephemeral: bool, expected: cid.NamespaceAdmissionStatus
) -> None:
    source = cid.CidProvenance.NATIVE_CONTROL_FRAME
    request = cid.BindRequest(
        "turn", name, source, tmp_path.resolve(), is_ephemeral=ephemeral
    )
    decision = cid.AgyCidBinder().admit_and_bind(request)
    assert decision.status is expected
    assert decision.bound is None


def test_runner_arms_once_and_idles_on_policy_change(tmp_path: Path) -> None:
    policy = {flags.SQLITE_REASONING_JSON_KEY: True}
    effects: list[fsm.FsmEffect] = []
    cfg = RunnerConfig(idle_poll_s=0.75)
    runner = AgyReasoningRunner(
        cfg,
        effects.extend,
        policy_eval=lambda: flags.resolve_sqlite_reasoning_flag(policy),
    )
    request = cid.BindRequest(
        "turn", "cid", cid.CidProvenance.PRE_SPAWN_RESUME, tmp_path.resolve()
    )
    try:
        assert runner.arm(request) is True
        assert runner.arm(request) is False
        policy[flags.SQLITE_REASONING_JSON_KEY] = False
        assert runner.poll_once() == cfg.idle_poll_s > 0
        assert effects == [fsm.StopPollingEffect("disabled")]
        assert runner.poll_once() == cfg.idle_poll_s
        assert runner.metrics().polls == 0
    finally:
        runner.stop_and_drain(allow_final_drain=False)


def test_empty_and_sealed_deliveries_skip_callback() -> None:
    deliveries: list[tuple[fsm.FsmEffect, ...]] = []
    runner = AgyReasoningRunner(RunnerConfig(), deliveries.append)
    assert runner._deliver(()) is False
    runner.cancel()
    assert runner._deliver((fsm.EmitReasoningDelta(0, "late", 1, True),)) is False
    assert deliveries == []
    assert runner.metrics().emitted_bytes == 0


@pytest.mark.parametrize("json_enabled", [True, False], ids=["json-on", "json-off"])
@pytest.mark.parametrize(
    ("env_value", "env_permits"),
    [
        pytest.param(None, True, id="unset"),
        pytest.param("", True, id="empty"),
        pytest.param("  ", True, id="whitespace"),
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("unknown", True),
        (" 0 ", False),
        (" FaLsE ", False),
        (" nO ", False),
        (" OfF ", False),
    ],
)
def test_sqlite_reasoning_env_veto_matches_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    json_enabled: bool,
    env_value: str | None,
    env_permits: bool,
) -> None:
    """RW-009 (F-029): only explicit negative env tokens can veto JSON opt-in."""
    monkeypatch.delenv(AGY_DYNAMIC_CONFIG_ENV, raising=False)
    if env_value is None:
        monkeypatch.delenv(flags.SQLITE_REASONING_ENV_KEY, raising=False)
    else:
        monkeypatch.setenv(flags.SQLITE_REASONING_ENV_KEY, env_value)
    path = tmp_path / "dynamic_config.json"
    _ = path.write_text(json.dumps({flags.SQLITE_REASONING_JSON_KEY: json_enabled}))
    runtime = AgyRuntime(
        AgyAdapterState("test", tmp_path / "ns"), AgyConfigResolver(tmp_path, {})
    )

    decision = evaluate_sqlite_reasoning_policy(config_path=path)
    reason = "enabled" if env_permits else "env_disabled"
    assert (decision.enabled, decision.reason) == (
        json_enabled and env_permits,
        reason if json_enabled else "json_disabled",
    )
    assert decision.env_permits is env_permits
    assert runtime.health_snapshot(draining=False)["sqlite_reasoning_mode"] == (
        "live" if decision.enabled else "off"
    )


def test_empty_config_path_has_no_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resume, "select_agy_config_path", lambda **_: ("", "none"))
    assert resume.agy_resume_config_sha256() == ""


def test_resume_anchor_is_single_use() -> None:
    provider = Mock(return_value=7)
    anchor = cid._ResumeAnchor(TurnContext("m", "high", "p"), provider, Mock())
    assert anchor.read("c1") == 7
    assert provider.call_count == 1
    assert anchor.read("c1") is None
    assert provider.call_count == 1
