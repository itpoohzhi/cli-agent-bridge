from __future__ import annotations

from unittest.mock import patch

import pytest

from core import agy_reasoning_proto
from core.agy_reasoning_flags import (
    SQLITE_REASONING_JSON_KEY as KEY,
    SqliteReasoningFlagDecision as Decision,
    env_permits_sqlite_reasoning,
    resolve_sqlite_reasoning_flag as resolve,
)
from core import agy_reasoning_fsm as fsm
from core.agy_reasoning_fsm import (
    ApplySnapshot,
    CommitReasoningDelivery,
    DropSnapshotEffect,
    EmitReasoningDelta,
    ExtendSlidingWindow,
    FsmPhase,
    StopPollingEffect,
    step_reasoning_fsm as step,
)
from core.agy_reasoning_proto import (
    ProtoExtractStatus as Status,
    ProtoReasoningExtract as Extract,
    extract_step_reasoning_text as extract,
)
from tests.test_agy_reasoning_runtime import Rig, rig as rig


@pytest.mark.parametrize(
    ("env", "permits"),
    [(v, True) for v in (None, "", "  ", " \t", "2", "maybe", "off!")]
    + [(v, True) for v in ("1", "true", "yes", "on", " TRUE ", "YeS")]
    + [(v, False) for v in ("0", "false", "no", "off")]
    + [(v, False) for v in (" 0 ", " FaLsE ", "NO", "\tOff\n")],
)
def test_flag_env_and_json(
    env: str | None, permits: bool, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_reason, why, mode, health_mode = (
        ("env_enabled", "enabled", "active", "live")
        if permits
        else ("env_disabled", "env_disabled", "off", "off")
    )
    reason = "env_unset" if env is None else env_reason
    assert env_permits_sqlite_reasoning(env) == (permits, reason)
    assert resolve({KEY: True}, env) == Decision(permits, why, mode, True, permits)
    assert resolve({KEY: False}, env) == Decision(
        False, "json_disabled", "off", False, permits
    )
    if env is not None:
        monkeypatch.setenv("AGY_SQLITE_REASONING_ENABLED", env)
    assert rig.health()["sqlite_reasoning_mode"] == health_mode
    assert bool(rig.turn().reasoning) is permits
    assert bool(rig.opens) is permits


def test_flag_requires_boolean_json_and_rejects_corruption() -> None:
    for snap, corrupt, reason in (
        (None, False, "json_missing"),
        ({}, False, "json_missing"),
        ({KEY: 1}, False, "json_invalid_type"),
        ({KEY: "true"}, False, "json_invalid_type"),
        ({KEY: True}, True, "json_corrupt"),
    ):
        actual = resolve(snap, "1", snapshot_corrupt=corrupt)
        assert actual == Decision(False, reason, "off", False, True)


def _field(tag: bytes, body: bytes) -> bytes:
    return tag + bytes((len(body),)) + body


def _text(body: bytes) -> bytes:
    return _field(b"\x1a", body)


def _root(body: bytes) -> bytes:
    return _field(b"\xa2\x01", body)


@pytest.mark.parametrize(
    "blob", (None, b"", b"\x08\x01", _root(b""), _root(_text(b"")), _text(b"outside"))
)
def test_proto_absent(blob: bytes | None) -> None:
    assert extract(blob) == Extract(Status.ABSENT, "", len(blob or b""))


def test_proto_rejects_oversized_before_view_or_decode() -> None:
    blob = memoryview(bytearray(16)).cast("I")
    with patch.object(agy_reasoning_proto, "_byte_view", side_effect=AssertionError):
        assert extract(blob, max_blob_bytes=15) == Extract(Status.OVERSIZED, "", 16)


def test_proto_last_nonempty_20_3_wins() -> None:
    fields = _text(b"second") + _text(b"last") + _text(b"")
    blob = _root(_text(b"first")) + _root(fields)
    start = blob.index(b"last")
    assert extract(blob) == Extract(Status.OK, "last", len(blob), (start, start + 4))


@pytest.mark.parametrize(
    "blob",
    (
        b"\x80",
        b"\x08" + b"\x80" * 10,
        b"\x0f",
        b"\x09" + b"x" * 7,
        b"\xa2\x01\x04\x1a\x01a",
        _root(b"\x1a\x03a"),
    ),
)
def test_proto_malformed_without_partial_delivery(blob: bytes) -> None:
    wire = _root(_text(b"valid")) + blob
    assert extract(wire) == Extract(Status.MALFORMED, "", len(wire))


@pytest.mark.parametrize("character", ("é", "€", "🙂"))
def test_proto_utf8_at_every_split(character: str) -> None:
    encoded = character.encode()
    for length in range(1, len(encoded)):
        blob = _root(_text(b"A" + encoded[:length]))
        span = (len(blob) - length - 1, len(blob))
        assert extract(blob) == Extract(Status.OK, "A", len(blob), span, length)
        assert extract(blob, final=True) == Extract(Status.OK, "A�", len(blob), span)
    assert extract(_root(_text(encoded))).text == character


def test_proto_cancellation_at_64_tags_across_levels() -> None:
    wire = _root(_text(b"seen")) + b"\x08\x01" * 61
    assert extract(wire, is_cancelled=lambda: True).text == "seen"
    wire += b"\x08\x01"
    cancelled = extract(wire, is_cancelled=lambda: True)
    assert cancelled == Extract(Status.CANCELLED, "", len(wire))


def _armed(watermark: int = 0) -> fsm.ReasoningFsmState:
    armed, effects = step(fsm.ReasoningFsmState(), fsm.InitializeTurn(True))
    assert (armed.phase, effects) == (FsmPhase.ARMED, ())
    return step(armed, fsm.BindAnchor(1, watermark, "pre_spawn"))[0]


def _snapshot(
    idx: int, text: str, *, status: int = 8, gen: int = 1, now: float = 10
) -> ApplySnapshot:
    return ApplySnapshot(
        gen, (fsm.StepDelta(idx, status, text, len(text.encode())),), now
    )


def _assert_drop(
    state: fsm.ReasoningFsmState, snap: ApplySnapshot, reason: str
) -> None:
    assert step(state, snap) == (state, (DropSnapshotEffect(reason),))


def test_fsm_locks_source_and_requires_anchor() -> None:
    state = step(fsm.ReasoningFsmState(), fsm.InitializeTurn(True))[0]
    _assert_drop(state, _snapshot(0, "unbound"), "stale_generation")
    for event in (
        fsm.InitializeTurn(False),
        fsm.InitializeTurn(True, fsm.ReasoningSourceMode.STDOUT_LEGACY),
    ):
        assert step(state, event) == (state, ())
        legacy, effects = step(fsm.ReasoningFsmState(), event)
        assert legacy.source_mode is fsm.ReasoningSourceMode.STDOUT_LEGACY
        assert legacy.phase is FsmPhase.DISABLED
        assert effects == (StopPollingEffect("disabled"),)


def test_fsm_watermark_prefix_growth_and_single_ordered_commit() -> None:
    state = _armed(5)
    assert step(state, _snapshot(4, "old")) == (state, ())
    first = ApplySnapshot(
        1, (fsm.StepDelta(5, 8, "é", 2), fsm.StepDelta(6, 3, "x", 1)), 10
    )
    grown, effects = step(state, first)
    assert step(state, first) == (grown, effects)
    assert effects == (
        CommitReasoningDelivery(5, 1),
        EmitReasoningDelta(5, "é", 1, True),
        EmitReasoningDelta(6, "x", 1, False),
        ExtendSlidingWindow(910),
    )
    assert not state.emitted_texts
    assert grown.phase is FsmPhase.STREAMING
    for status, text, delta in ((8, "é🙂", "🙂"), (3, "é🙂終", "終")):
        snap = _snapshot(5, text, status=status)
        grown, effects = step(grown, snap)
        assert effects == (
            EmitReasoningDelta(5, delta, 1, False),
            ExtendSlidingWindow(910),
        )
        assert step(grown, snap) == (grown, ())
    assert dict(grown.emitted_texts) == {5: "é🙂終", 6: "x"}
    for mismatch in ("", "é", "wrong"):
        _assert_drop(grown, _snapshot(5, mismatch), "prefix_mismatch")


def test_fsm_ack_requires_fresh_generation_and_prunes_old_steps() -> None:
    state = step(_armed(2), _snapshot(2, "committed"))[0]
    state = step(state, _snapshot(6, "retained"))[0]
    assert step(state, fsm.CompleteSyntheticAck(2, 4)) == (state, ())
    ack = step(state, fsm.BeginSyntheticAck())[0]
    _assert_drop(ack, _snapshot(3, "ack", gen=2), "in_ack")
    assert step(ack, fsm.CompleteSyntheticAck(1, 4)) == (ack, ())
    assert step(ack, fsm.BindAnchor(3, 0, "native_control")) == (ack, ())
    resumed, effects = step(ack, fsm.CompleteSyntheticAck(2, 4))
    assert (resumed.phase, resumed.watermark, effects) == (FsmPhase.STREAMING, 4, ())
    assert dict(resumed.emitted_texts) == {6: "retained"}
    _assert_drop(resumed, _snapshot(4, "old gen"), "stale_generation")
    assert step(resumed, _snapshot(3, "ack", gen=2)) == (resumed, ())
    assert step(resumed, _snapshot(6, "retained", gen=2)) == (resumed, ())
    assert step(resumed, _snapshot(4, "new", gen=2))[1] == (
        EmitReasoningDelta(4, "new", 2, False),
        ExtendSlidingWindow(910),
    )


def test_fsm_binding_is_monotonic() -> None:
    state = _armed(4)
    assert step(state, fsm.BindAnchor(0, 9, "native_control")) == (state, ())
    state = step(state, fsm.BindAnchor(2, 3, "native_control"))[0]
    assert (state.generation, state.watermark) == (2, 4)
    assert state.source_provenance == "native_control"
    state = step(
        step(state, fsm.BeginSyntheticAck())[0], fsm.CompleteSyntheticAck(3, 0)
    )[0]
    assert (state.generation, state.watermark) == (3, 4)


def test_fsm_window_moves_only_on_useful_delta_and_stops_at_safety_cap() -> None:
    config = fsm.FsmConfig(idle_timeout_s=5, safety_cap_deadline_s=20)
    first, effects = step(_armed(), _snapshot(0, "a", now=10), config)
    assert effects[-1] == ExtendSlidingWindow(15)
    for snap in (
        ApplySnapshot(1, (), 12),
        _snapshot(0, "a", now=13),
        _snapshot(1, "x", status=2),
    ):
        assert step(first, snap, config) == (first, ())
    later, effects = step(first, _snapshot(0, "abc", now=18), config)
    assert effects == (EmitReasoningDelta(0, "bc", 1, False), ExtendSlidingWindow(20))
    closed, effects = step(later, _snapshot(0, "abcd", now=20), config)
    assert closed.phase is FsmPhase.DRAINED
    assert effects == (StopPollingEffect("safety_cap_reached"),)


@pytest.mark.parametrize(
    ("event", "phase", "drop_reason"),
    (
        (fsm.MarkContentObserved(), FsmPhase.DRAINED, "terminal_barrier"),
        (fsm.FinishFinalDrain(), FsmPhase.DRAINED, "terminal_barrier"),
        (fsm.DisableMidTurn(), FsmPhase.DISABLED, "disabled"),
        (fsm.CancelOrDisconnect("disconnect"), FsmPhase.CLOSED, "terminal_barrier"),
    ),
)
def test_fsm_final_drain_never_reopens(
    event: fsm.ReasoningEvent, phase: FsmPhase, drop_reason: str
) -> None:
    draining = step(_armed(), fsm.BeginFinalDrain())[0]
    assert draining.phase is FsmPhase.DRAINING
    draining, effects = step(draining, _snapshot(0, "last"))
    assert draining.phase is FsmPhase.DRAINING
    assert effects[1] == EmitReasoningDelta(0, "last", 1, True)
    terminal, effects = step(draining, event)
    stop_reason = (
        event.reason if isinstance(event, fsm.CancelOrDisconnect) else drop_reason
    )
    assert (terminal.phase, effects) == (phase, (StopPollingEffect(stop_reason),))
    for ignored in (
        fsm.BeginFinalDrain(),
        fsm.InitializeTurn(True),
        fsm.BindAnchor(2, 0, "native_control"),
    ):
        assert step(terminal, ignored) == (terminal, ())
    assert terminal.source_mode is fsm.ReasoningSourceMode.SQLITE
    _assert_drop(terminal, _snapshot(0, "last late"), drop_reason)
    if phase is FsmPhase.DISABLED:
        assert not terminal.emitted_texts


@pytest.mark.parametrize("text", ("é", "🙂"))
def test_fsm_default_budget_caps_on_utf8_boundary(text: str) -> None:
    cap = 2_097_152
    prefix = "x" * (cap - 2)
    state, effects = step(_armed(), _snapshot(0, prefix + text))
    expected = prefix + text if text == "é" else prefix
    assert effects == (
        CommitReasoningDelivery(0, 1),
        EmitReasoningDelta(0, expected, 1, True),
        StopPollingEffect("turn_cap_reached"),
    )
    assert state.phase is FsmPhase.DRAINED
    assert state.total_emitted_bytes == len(expected.encode())
    _assert_drop(state, _snapshot(1, "late"), "terminal_barrier")
