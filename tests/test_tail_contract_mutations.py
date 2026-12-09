from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import pytest

from core import first_progress_header as header
from core import first_progress_policy as first
from core import sterile_runtime_tree as tree
from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import retry_strategy as retry
from core.stream_deadline_contract import DeadlineInputs

Parser = Callable[[header.HeaderInput], header.HeaderParseResult]
Transition = Callable[
    [fsm.ProtocolState, fsm.ProtocolEvent], fsm.TransitionResult
]
RetryStep = Callable[
    [retry.ReconnectState, retry.RetryPolicySnapshot], retry.RetryDecision
]
Verifier = Callable[[Path], tuple[bool, str]]

_TERMINAL_EFFECTS = frozenset(
    (fsm.EffectKind.EMIT_ERROR, fsm.EffectKind.EMIT_TERMINAL)
)


@dataclass(frozen=True)
class _Baseline:
    first_event_s: float = 120.0
    idle_s: float = 37.0
    safety_cap_s: float = 900.0


def _resolve_baseline(_inputs: DeadlineInputs) -> _Baseline:
    return _Baseline()


def _qoder(home: Path) -> tuple[Path, Path]:
    qoder = home / ".qoder"
    scan = qoder / "plugins" / "data" / "security-scan"
    scan.mkdir(parents=True, mode=0o700)
    for directory in (qoder, scan.parent.parent, scan.parent, scan):
        directory.chmod(0o700)
    return qoder, scan


def _accept_dirty_tree(_qoder: Path) -> tuple[bool, str]:
    return True, "ok"


def _assert_dirty_rejected(verify: Verifier, qoder: Path) -> None:
    assert verify(qoder) == (False, "zero_canon_dirty_home")


@pytest.mark.parametrize("kind", ("file", "symlink"))
def test_req01_dirty_tree_kills_acceptance_mutant(
    tmp_path: Path, kind: str
) -> None:
    qoder, scan = _qoder(tmp_path)
    assert tree.verify_qoder_runtime_plugins_tree(qoder) == (True, "ok")
    if kind == "file":
        _ = (scan / "evil.txt").write_text("payload", encoding="utf-8")
    else:
        target = tmp_path / "empty-target"
        target.mkdir(mode=0o700)
        scan.rmdir()
        scan.symlink_to(target, target_is_directory=True)
    _assert_dirty_rejected(tree.verify_qoder_runtime_plugins_tree, qoder)
    with pytest.raises(AssertionError):
        _assert_dirty_rejected(_accept_dirty_tree, qoder)


def _accept_invalid_header(
    _headers: header.HeaderInput,
) -> header.HeaderParseResult:
    return header.HeaderParseResult(present=True, value_s=240.0)


def _assert_header_rejected(
    parser: Parser, headers: header.HeaderInput
) -> None:
    try:
        _ = parser(headers)
    except header.InvalidFirstProgressHeaderError:
        return
    raise AssertionError("invalid first-progress header was accepted")


@pytest.mark.parametrize(
    "values",
    (
        ("2.4e2",),
        ("240", "240"),
        ("1200.01",),
    ),
    ids=("scientific-notation", "duplicate", "above-hard-ceiling"),
)
def test_req02_parser_kills_permissive_mutant(
    values: tuple[str, ...],
) -> None:
    headers = [
        (
            header.FIRST_PROGRESS_HEADER_NAME
            if index == 0
            else header.FIRST_PROGRESS_HEADER_NAME.lower(),
            value,
        )
        for index, value in enumerate(values)
    ]
    _assert_header_rejected(header.parse_first_progress_header, headers)
    with pytest.raises(AssertionError):
        _assert_header_rejected(_accept_invalid_header, headers)


def _assert_baselines(snapshot: first.FirstProgressSnapshot) -> None:
    assert snapshot.baseline_safety_cap_s == 900.0
    assert snapshot.baseline_idle_s == 37.0


def test_req02_snapshot_preserves_baselines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(first, "resolve_deadlines", _resolve_baseline)
    snapshot = first.bind_first_progress_snapshot(
        cast(DeadlineInputs, object()),
        header_override_s=240.0,
        enabled=True,
        total_budget_s=2000.0,
    )
    _assert_baselines(snapshot)
    assert snapshot.baseline_first_event_s == 120.0
    assert snapshot.effective_first_event_s == 240.0
    for mutant in (
        replace(snapshot, baseline_safety_cap_s=240.0),
        replace(snapshot, baseline_idle_s=240.0),
    ):
        with pytest.raises(AssertionError):
            _assert_baselines(mutant)


def _will_retry_event(epoch: int = 7) -> fsm.ProtocolEvent:
    return fsm.ProtocolEvent(
        kind=fsm.EventKind.SERVER_FRAME,
        epoch=epoch,
        payload={
            "jsonrpc": "2.0",
            "method": "error",
            "params": {
                "threadId": "thread",
                "turnId": "turn",
                "willRetry": True,
                "error": {"message": "connection interrupted"},
            },
        },
    )


def terminal_effect_duplication_mutant(
    state: fsm.ProtocolState, event: fsm.ProtocolEvent
) -> fsm.TransitionResult:
    next_state, effects = fsm.transition(state, event)
    if state.phase is fsm.ProtocolPhase.FAILED:
        effects = (
            *effects,
            fsm.ProtocolEffect(fsm.EffectKind.EMIT_ERROR),
        )
    return next_state, effects


def _assert_fsm_terminal_once(step: Transition) -> None:
    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.TURN_ACTIVE,
        epoch=7,
        thread_id="thread",
        turn_id="turn",
        zero_canon=True,
        retry_policy=retry.RetryPolicySnapshot(True, 2),
    )
    terminal_count = 0
    for index in range(6):
        previous = state
        state, effects = step(state, _will_retry_event())
        terminal_count += sum(
            effect.kind in _TERMINAL_EFFECTS for effect in effects
        )
        if index < 2:
            assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        else:
            assert state.phase is fsm.ProtocolPhase.FAILED
        if previous.phase is fsm.ProtocolPhase.FAILED:
            assert state == previous
            assert effects == ()
    assert terminal_count == 1


def test_req03_fsm_kills_terminal_effect_duplication_mutant() -> None:
    _assert_fsm_terminal_once(fsm.transition)
    with pytest.raises(AssertionError):
        _assert_fsm_terminal_once(terminal_effect_duplication_mutant)


def _retry_step(
    state: retry.ReconnectState, policy: retry.RetryPolicySnapshot
) -> retry.RetryDecision:
    return retry.on_will_retry(
        state, policy, thread_id="thread", turn_id="turn", epoch=7
    )


def _retry_terminal_mutant(
    state: retry.ReconnectState, policy: retry.RetryPolicySnapshot
) -> retry.RetryDecision:
    decision = _retry_step(state, policy)
    return replace(decision, should_fail=True) if state.terminal else decision


def _assert_retry_terminal_once(step: RetryStep) -> None:
    policy = retry.RetryPolicySnapshot(True, 2)
    for initially_terminal in (False, True):
        state = retry.ReconnectState(
            terminal=initially_terminal,
            thread_id="thread",
            turn_id="turn",
            epoch=7,
        )
        failures = 0
        for _ in range(6):
            previous = state
            decision = step(state, policy)
            state = decision.state
            failures += int(decision.should_fail)
            if previous.terminal:
                assert state == previous
                assert not decision.should_fail
                assert decision.reason == "already_terminal"
        assert failures == (0 if initially_terminal else 1)
        assert state.terminal


def test_req03_retry_kills_terminal_verdict_duplication_mutant() -> None:
    _assert_retry_terminal_once(_retry_step)
    with pytest.raises(AssertionError):
        _assert_retry_terminal_once(_retry_terminal_mutant)


@pytest.mark.parametrize(
    "window_s", (60.05, 86.88, 106.47), ids=("p50", "p90", "max")
)
def test_g_2_02_timestamped_calibration_replay(window_s: float) -> None:
    # N=54 is the reported calibration size. Only summary timings were
    # supplied; these deterministic replays are synthetic, not raw samples.
    calibration_n = 54
    timestamps = tuple(round(window_s * 1000 * index / 3) for index in range(4))
    failure_indices: dict[int, int] = {}
    failure_times: dict[int, int] = {}
    for limit in (2, 3):
        policy = retry.RetryPolicySnapshot(True, limit)
        state = retry.ReconnectState(epoch=7)
        for index, timestamp in enumerate(timestamps, start=1):
            decision = retry.on_will_retry(
                state,
                policy,
                thread_id="thread",
                turn_id="turn",
                epoch=7,
                monotonic_ms=timestamp,
            )
            state = decision.state
            assert decision.trace is not None
            assert decision.trace.monotonic_ms == timestamp
            assert decision.trace.seen == state.seen
            if decision.should_fail:
                failure_indices[limit] = index
                failure_times[limit] = timestamp
                break
        assert state.terminal
        assert state.seen == limit + 1
        active = retry.ReconnectState(
            seen=limit, thread_id="thread", turn_id="turn", epoch=7
        )
        recovered = retry.on_useful_progress(
            active, thread_id="thread", turn_id="turn", epoch=7,
            monotonic_ms=timestamps[-1] + 1,
        )
        assert recovered.state.seen == 0
        assert not recovered.state.terminal
        assert not recovered.should_fail
        resumed = _retry_step(recovered.state, policy)
        assert resumed.state.seen == 1
        assert not resumed.should_fail
    assert calibration_n == 54
    assert failure_indices == {2: 3, 3: 4}
    assert failure_times[2] < failure_times[3]
