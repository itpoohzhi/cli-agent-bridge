"""L1 integration tests: Codex protocol FSM x retry_strategy `willRetry` fast-fail."""

from __future__ import annotations

import pytest

from core.stdio_resident import codex_protocol_fsm as fsm
from core.stdio_resident import rate_limit_env as rle

_THREAD = "thr-1"
_TURN = "turn-1"
_EPOCH = 3
_FLAG = "BRIDGE_CODEX_ZC_RECONNECT_FAST_FAIL_ENABLED"


def _state(*, zero_canon: bool, turn_id: str | None = _TURN) -> fsm.ProtocolState:
    return fsm.ProtocolState(phase=fsm.ProtocolPhase.TURN_ACTIVE, epoch=_EPOCH, next_request_id=7, thread_id=_THREAD, turn_id=turn_id, zero_canon=zero_canon)


def _frame(method: str, params: dict[str, object], *, epoch: int | None = _EPOCH) -> fsm.ProtocolEvent:
    return fsm.ProtocolEvent(kind=fsm.EventKind.SERVER_FRAME, payload={"jsonrpc": "2.0", "method": method, "params": params}, epoch=epoch)


def _will_retry(*, epoch: int | None = _EPOCH) -> fsm.ProtocolEvent:
    return _frame("error", {"threadId": _THREAD, "turnId": _TURN, "willRetry": True, "error": {"message": "upstream reconnect"}}, epoch=epoch)


def _delta(text: str, *, turn_id: str = _TURN) -> fsm.ProtocolEvent:
    return _frame("item/agentMessage/delta", {"threadId": _THREAD, "turnId": turn_id, "itemId": "item-1", "delta": text})


def _of_kind(effects: tuple[fsm.ProtocolEffect, ...], kind: fsm.EffectKind) -> list[fsm.ProtocolEffect]:
    return [eff for eff in effects if eff.kind is kind]


@pytest.fixture(autouse=True)
def _retry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rle, "ignore_retry", lambda _error: True)
    monkeypatch.setenv(_FLAG, "1")


def test_zero_canon_third_will_retry_fails_fast() -> None:
    state = _state(zero_canon=True)
    for expected_seen in (1, 2):
        state, effects = fsm.transition(state, _will_retry())
        assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        assert state.retry_errors_seen == expected_seen
        assert effects == ()
    state, effects = fsm.transition(state, _will_retry())
    assert state.phase is fsm.ProtocolPhase.FAILED
    assert state.error_code == "resident_protocol_failed"
    assert len(_of_kind(effects, fsm.EffectKind.EMIT_ERROR)) == 1
    assert "willRetry limit 2 exceeded" in (state.error_message or "")


def test_standard_profile_keeps_baseline_limit() -> None:
    state = _state(zero_canon=False)
    for expected_seen in (1, 2, 3):
        state, effects = fsm.transition(state, _will_retry())
        assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        assert state.retry_errors_seen == expected_seen
        assert effects == ()
    state, effects = fsm.transition(state, _will_retry())
    assert state.phase is fsm.ProtocolPhase.FAILED
    assert state.error_code == "resident_protocol_failed"
    assert len(_of_kind(effects, fsm.EffectKind.EMIT_ERROR)) == 1
    assert "willRetry limit 3 exceeded" in (state.error_message or "")


def test_delta_between_will_retry_resets_counter() -> None:
    state = _state(zero_canon=True)
    for _ in range(2):
        state, _ = fsm.transition(state, _will_retry())
    assert state.retry_errors_seen == 2
    state, effects = fsm.transition(state, _delta("hello"))
    assert state.retry_errors_seen == 0
    assert [str(eff.payload["delta"]) for eff in _of_kind(effects, fsm.EffectKind.EMIT_DELTA)] == ["hello"]
    for expected_seen in (1, 2):
        state, effects = fsm.transition(state, _will_retry())
        assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        assert state.retry_errors_seen == expected_seen
        assert effects == ()


def test_foreign_epoch_event_is_fenced() -> None:
    state = _state(zero_canon=True)
    state, _ = fsm.transition(state, _will_retry())
    assert state.retry_errors_seen == 1
    fenced, effects = fsm.transition(state, _will_retry(epoch=_EPOCH + 7))
    assert fenced is state
    assert effects == ()
    assert fenced.retry_errors_seen == 1
    assert fenced.phase is fsm.ProtocolPhase.TURN_ACTIVE


def test_chunk_split_delta_preserves_text_and_counter() -> None:
    state = _state(zero_canon=True)
    state, _ = fsm.transition(state, _will_retry())
    assert state.retry_errors_seen == 1
    chunks = ("При", "вет, ", "мир")
    collected: list[str] = []
    for chunk in chunks:
        state, effects = fsm.transition(state, _delta(chunk))
        assert state.retry_errors_seen == 0
        collected.extend(str(eff.payload["delta"]) for eff in _of_kind(effects, fsm.EffectKind.EMIT_DELTA))
    assert "".join(collected) == "Привет, мир"
    state, _ = fsm.transition(state, _will_retry())
    assert state.retry_errors_seen == 1
    foreign, effects = fsm.transition(state, _delta("x", turn_id="turn-other"))
    assert effects == ()
    assert foreign.retry_errors_seen == 1


def test_repeated_will_retry_after_failed_emits_single_terminal() -> None:
    state = _state(zero_canon=True)
    errors = 0
    for _ in range(3):
        state, effects = fsm.transition(state, _will_retry())
        errors += len(_of_kind(effects, fsm.EffectKind.EMIT_ERROR))
    assert state.phase is fsm.ProtocolPhase.FAILED
    assert errors == 1
    for _ in range(2):
        state, effects = fsm.transition(state, _will_retry())
        assert effects == ()
        assert state.phase is fsm.ProtocolPhase.FAILED
    assert state.error_code == "resident_protocol_failed"


def test_turn_started_initializes_retry_policy() -> None:
    state = _state(zero_canon=True, turn_id=None)
    state, effects = fsm.transition(state, _frame("turn/started", {"threadId": _THREAD, "turn": {"id": _TURN}}))
    assert state.turn_id == _TURN
    assert state.retry_policy is not None
    assert len(_of_kind(effects, fsm.EffectKind.EMIT_TURN_ACK)) == 1
    state, _ = fsm.transition(state, _will_retry())
    assert state.retry_errors_seen == 1


def test_warm_multiturn_rebinds_retry_policy_on_env_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_FLAG, "1")
    state = fsm.ProtocolState(
        phase=fsm.ProtocolPhase.THREAD_READY,
        epoch=_EPOCH,
        next_request_id=7,
        thread_id=_THREAD,
        zero_canon=True,
    )
    start = fsm.ProtocolEvent(kind=fsm.EventKind.START_TURN, payload={"prompt": "hello", "zero_canon": True})
    state, effects = fsm.transition(state, start)
    assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
    assert len(_of_kind(effects, fsm.EffectKind.SEND_FRAME)) == 1
    first_policy = state.retry_policy
    assert first_policy is not None
    assert first_policy.max_will_retry_count == 2
    state, _ = fsm.transition(state, _frame("turn/started", {"threadId": _THREAD, "turn": {"id": _TURN}}, epoch=state.epoch))
    for expected_seen in (1, 2):
        state, effects = fsm.transition(state, _will_retry(epoch=state.epoch))
        assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        assert state.retry_errors_seen == expected_seen
        assert state.retry_policy is first_policy
        assert effects == ()
    state, effects = fsm.transition(
        state,
        _frame("turn/completed", {"threadId": _THREAD, "turn": {"id": _TURN, "status": "completed"}}, epoch=state.epoch),
    )
    assert state.phase is fsm.ProtocolPhase.COMPLETED
    assert state.thread_id == _THREAD
    assert state.zero_canon is True
    assert state.retry_errors_seen == 0
    assert state.retry_policy is None
    assert len(_of_kind(effects, fsm.EffectKind.EMIT_TERMINAL)) == 1

    monkeypatch.setenv(_FLAG, "0")
    previous_epoch = state.epoch
    state, effects = fsm.transition(state, start)
    assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
    assert state.thread_id == _THREAD
    assert state.zero_canon is True
    assert state.epoch == previous_epoch + 1
    assert len(_of_kind(effects, fsm.EffectKind.SEND_FRAME)) == 1
    second_policy = state.retry_policy
    assert second_policy is not None
    assert second_policy is not first_policy
    assert second_policy.max_will_retry_count == 3
    state, _ = fsm.transition(
        state,
        _frame("turn/started", {"threadId": _THREAD, "turn": {"id": "turn-2"}}, epoch=state.epoch),
    )
    assert state.turn_id == "turn-2"
    assert state.retry_policy is second_policy

    monkeypatch.setenv(_FLAG, "1")
    for expected_seen in (1, 2, 3):
        state, effects = fsm.transition(
            state,
            _frame(
                "error",
                {"threadId": _THREAD, "turnId": "turn-2", "willRetry": True, "error": {"message": "upstream reconnect"}},
                epoch=state.epoch,
            ),
        )
        assert state.phase is fsm.ProtocolPhase.TURN_ACTIVE
        assert state.retry_errors_seen == expected_seen
        assert state.retry_policy is second_policy
        assert effects == ()
    state, effects = fsm.transition(
        state,
        _frame(
            "error",
            {"threadId": _THREAD, "turnId": "turn-2", "willRetry": True, "error": {"message": "upstream reconnect"}},
            epoch=state.epoch,
        ),
    )
    assert state.phase is fsm.ProtocolPhase.FAILED
    assert state.retry_policy is None
    assert state.error_code == "resident_protocol_failed"
    assert "willRetry limit 3 exceeded" in (state.error_message or "")
    assert len(_of_kind(effects, fsm.EffectKind.EMIT_ERROR)) == 1
