"""Проверки безопасности повторов, классификации и освобождения слотов."""

import asyncio
from itertools import product

import pytest

from core.v2_attempt import AttemptFsm, BridgeResult, DeliveryState, SlotTracker, classify_turn_result


@pytest.mark.parametrize("delivery", list(DeliveryState))
@pytest.mark.parametrize("attempt_index", [-1, 0, 1, 2, 3])
@pytest.mark.parametrize("max_attempts", [0, 1, 2, 3])
@pytest.mark.parametrize("remaining_budget_s", [-1.0, 0.0, 0.5])
def test_retry_matrix(
    delivery: DeliveryState, attempt_index: int, max_attempts: int, remaining_budget_s: float
) -> None:
    expected = delivery in {DeliveryState.NOT_SENT, DeliveryState.REJECTED_BEFORE_EXECUTION} and attempt_index < max_attempts and remaining_budget_s > 0
    assert AttemptFsm.decide_retry(delivery, attempt_index, max_attempts, remaining_budget_s) is expected


def test_retry_defaults() -> None:
    assert AttemptFsm.decide_retry(DeliveryState.NOT_SENT, 1)
    assert not AttemptFsm.decide_retry(DeliveryState.NOT_SENT, 2)


@pytest.mark.parametrize("has_text,has_reasoning,has_tool_calls,has_error", list(product([False, True], repeat=4)))
def test_result_channels(has_text: bool, has_reasoning: bool, has_tool_calls: bool, has_error: bool) -> None:
    result = classify_turn_result(
        has_text=has_text, has_reasoning=has_reasoning, has_tool_calls=has_tool_calls, has_error=has_error
    )
    if has_error:
        assert result is BridgeResult.FAILED
    elif has_text or has_reasoning or has_tool_calls:
        assert result is BridgeResult.SUCCESS
    else:
        assert result is BridgeResult.EMPTY_RESULT


def test_empty_response_is_terminal() -> None:
    result = classify_turn_result(has_text=False, has_reasoning=False, has_tool_calls=False, has_error=False)
    assert result is BridgeResult.EMPTY_RESULT
    assert not AttemptFsm.decide_retry(DeliveryState.RESPONSE_STARTED, 0)


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_slot_release_on_exception(error_type: type[BaseException]) -> None:
    tracker = SlotTracker()
    with pytest.raises(error_type):
        with tracker as acquired:
            assert acquired is tracker
            assert tracker.active_slots == 1
            raise error_type()
    assert tracker.active_slots == 0
    assert tracker.leaked_total == 0


def test_nested_slot_contexts() -> None:
    tracker = SlotTracker()
    with tracker:
        with tracker:
            assert tracker.active_slots == 2
        assert tracker.active_slots == 1
    assert tracker.active_slots == tracker.leaked_total == 0


def test_explicit_acquire_release() -> None:
    tracker = SlotTracker()
    tracker.acquire()
    try:
        assert tracker.active_slots == 1
        assert tracker.leaked_total == 1
    finally:
        tracker.release()
    assert tracker.active_slots == tracker.leaked_total == 0
    with pytest.raises(RuntimeError):
        tracker.release()
    assert tracker.active_slots == tracker.leaked_total == 0
