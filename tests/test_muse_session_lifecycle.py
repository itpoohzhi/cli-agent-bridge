"""Unit tests for the Muse MSP v1 session lifecycle store and retaining driver."""

# pyright: reportAny=false, reportExplicitAny=false, reportPrivateUsage=false
from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import MappingProxyType
from typing import Any

import pytest

from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_lifecycle import (
    MuseRetainingDriver, MuseSessionLifecycleStore, SessionKey, SessionPlan, select_final_usage,
)


def _key(**overrides: Any) -> SessionKey:
    base = dict(handle_id="h1:42", generation=1, model_id="m", eff_cwd="/tmp",
                scope_key="ph|", conversation_key="conv-1")
    return SessionKey(**(base | overrides))


def _plan(store: MuseSessionLifecycleStore, key: SessionKey, **kwargs: Any) -> SessionPlan:
    return store.plan_turn(key, **({"zero_canon": False, "new_thread": False} | kwargs))


class _FakeHandle:
    def __init__(self, pid: int = 42, generation: int = 1) -> None:
        self.pid = pid
        self.generation = generation


class _BaseDriverSpy(MuseRetainingDriver):
    """Keep lifecycle methods real; record calls at the base driver boundary."""

    def __init__(self, start_ok: bool = True) -> None:
        super().__init__({"model_id": "cfg-model"})
        self.start_ok = start_ok
        self.super_prepare_calls: list[dict[str, Any]] = []
        self.teardown_calls: list[Any] = []
        self.retire_calls: list[bytes] = []

    def _super_prepare(self, handle: Any, ctx: Any, timeout_s: float = 10.0) -> bool:
        self.super_prepare_calls.append(dict(ctx))
        return self.start_ok

    def _super_teardown(self, handle: Any, ctx: Any, timeout_s: float = 2.0) -> bool:
        self.teardown_calls.append(ctx)
        return True

    def _send_and_wait_ack(self, handle: Any, payload: bytes, match_fn: Any, timeout_s: float) -> bool:
        self.retire_calls.append(payload)
        return True


_StubDriver = _BaseDriverSpy


@pytest.fixture(autouse=True)
def _stub_base_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(MuseMspDriver, "prepare_turn", _BaseDriverSpy._super_prepare)
    monkeypatch.setattr(MuseMspDriver, "perform_turn_teardown", _BaseDriverSpy._super_teardown)


def test_plan_turn_starts_new_for_empty_conversation_key() -> None:
    plan = _plan(MuseSessionLifecycleStore(), _key(conversation_key="  "))
    assert plan.start_new and plan.leave_after_turn
    assert plan.retire_sid is None
    assert plan.require_full_prompt is False


def test_plan_turn_empty_key_requires_full_prompt_for_delta() -> None:
    plan = _plan(MuseSessionLifecycleStore(), _key(conversation_key=""), tracker_action="delta")
    assert plan.require_full_prompt and plan.leave_after_turn


def test_plan_turn_zero_canon_never_requires_full_prompt() -> None:
    plan = _plan(MuseSessionLifecycleStore(), _key(), zero_canon=True, tracker_action="delta")
    assert plan.require_full_prompt is False
    assert plan.leave_after_turn is True


def test_plan_turn_new_thread_retires_existing_and_is_ephemeral() -> None:
    store, key = MuseSessionLifecycleStore(), _key()
    first = _plan(store, key)
    store.commit_turn(key, first, ok=True)
    second = _plan(store, key, new_thread=True)
    assert second.start_new and second.leave_after_turn
    assert second.retire_sid == first.sid
    assert second.require_full_prompt is False


def test_plan_turn_retains_identical_key_with_positive_generation() -> None:
    store, key = MuseSessionLifecycleStore(), _key()
    first = _plan(store, key)
    store.commit_turn(key, first, ok=True)
    assert _plan(store, key) == SessionPlan(first.sid, False, None, False, False)


def test_plan_turn_generation_zero_never_retains() -> None:
    store, key = MuseSessionLifecycleStore(), _key(generation=0)
    first = _plan(store, key)
    store.commit_turn(key, first, ok=True)
    second = _plan(store, key)
    assert second.start_new is True
    assert second.retire_sid == first.sid
    assert second.leave_after_turn is False


def test_plan_turn_changed_key_retires_and_requires_full_for_delta() -> None:
    store = MuseSessionLifecycleStore()
    first = _plan(store, _key())
    store.commit_turn(_key(), first, ok=True)
    second = _plan(store, _key(model_id="other"), tracker_action="delta")
    assert second.start_new and second.require_full_prompt
    assert second.retire_sid == first.sid
    assert second.leave_after_turn is False


def test_plan_turn_standard_full_action_does_not_require_full_prompt() -> None:
    plan = _plan(MuseSessionLifecycleStore(), _key(), tracker_action="full")
    assert plan.require_full_prompt is False
    assert plan.leave_after_turn is False


def test_plan_turn_ephemeral_branch_never_stores_session() -> None:
    store = MuseSessionLifecycleStore()
    plan = _plan(store, _key(), zero_canon=True)
    assert store.commit_turn(_key(), plan, ok=True) == plan.sid
    assert store.drain() == []


def test_commit_turn_stores_when_ok_and_not_leaving() -> None:
    store, key = MuseSessionLifecycleStore(), _key()
    plan = _plan(store, key)
    assert store.commit_turn(key, plan, ok=True) is None
    assert store.invalidate(key.handle_id) == plan.sid


def test_commit_turn_not_ok_pops_and_returns_sid() -> None:
    store, key = MuseSessionLifecycleStore(), _key()
    plan = _plan(store, key)
    store.commit_turn(key, plan, ok=True)
    assert store.commit_turn(key, plan, ok=False) == plan.sid
    assert store.invalidate(key.handle_id) is None


def test_invalidate_returns_none_for_unknown_handle() -> None:
    assert MuseSessionLifecycleStore().invalidate("missing") is None


def test_drain_returns_all_sids_and_clears_store() -> None:
    store = MuseSessionLifecycleStore()
    a, b = _key(handle_id="a"), _key(handle_id="b")
    plan_a, plan_b = _plan(store, a), _plan(store, b)
    store.commit_turn(a, plan_a, ok=True)
    store.commit_turn(b, plan_b, ok=True)
    assert sorted(store.drain()) == sorted([plan_a.sid, plan_b.sid])
    assert store.drain() == []


def test_select_final_usage_prefers_last_late_frame() -> None:
    late = [{"total": 2}, {"total": 3}]
    assert select_final_usage({"total": 1}, late) is late[-1]


def test_select_final_usage_falls_back_to_terminal() -> None:
    terminal = {"total": 1}
    assert select_final_usage(terminal, []) is terminal
    assert select_final_usage(None, []) is None


def test_select_final_usage_never_sums_cumulative_counters() -> None:
    terminal = {"prompt_tokens": 10, "completion_tokens": 5}
    late = [{"prompt_tokens": 12, "completion_tokens": 7}]
    assert select_final_usage(terminal, late) == {"prompt_tokens": 12, "completion_tokens": 7}


def test_build_key_from_context() -> None:
    driver, handle = _StubDriver(), _FakeHandle(pid=7, generation=3)
    key = driver._build_key(handle, {
        "model_id": " ctx-model ", "cwd": "/work", "principal_hash": "ph",
        "review_profile": "default", "conversation_key": " c1 ",
    })
    assert key == SessionKey(f"{id(handle)}:7", 3, "ctx-model", "/work", "ph|default", "c1")


def test_build_key_ephemeral_and_fallbacks() -> None:
    driver, handle = _StubDriver(), _FakeHandle(pid=7, generation=0)
    key = driver._build_key(handle, {"ephemeral": True, "conversation_key": "c1"})
    assert key == SessionKey(f"{id(handle)}:7", 0, "cfg-model", "", "|", "")


def test_prepare_turn_starts_new_and_commits_session() -> None:
    driver, handle = _BaseDriverSpy(), _FakeHandle()
    ctx: dict[str, Any] = {"conversation_key": "c1", "cwd": "/w"}
    assert driver.prepare_turn(handle, ctx, 5.0) is True
    plan = ctx["_muse_session_plan"]
    assert isinstance(plan, SessionPlan) and plan.start_new
    assert ctx["_msp_session_id"] == driver._last_session_id == plan.sid
    assert isinstance(ctx["_muse_session_key"], SessionKey)
    assert len(driver.super_prepare_calls) == 1
    assert driver.lifecycle.invalidate(ctx["_muse_session_key"].handle_id) == plan.sid


def test_prepare_turn_retains_session_without_session_start() -> None:
    driver, handle = _BaseDriverSpy(), _FakeHandle()
    ctx: dict[str, Any] = {"conversation_key": "c1", "cwd": "/w"}
    assert driver.prepare_turn(handle, ctx, 5.0) is True
    first_plan = ctx["_muse_session_plan"]
    assert len(driver.super_prepare_calls) == 1
    driver.super_prepare_calls.clear()
    second_ctx: dict[str, Any] = {"conversation_key": "c1", "cwd": "/w"}
    assert driver.prepare_turn(handle, second_ctx, 5.0) is True
    assert second_ctx["_muse_session_plan"].sid == first_plan.sid
    assert second_ctx["_muse_session_plan"].start_new is False
    assert driver.super_prepare_calls == []


def test_prepare_turn_failed_start_does_not_retain_session() -> None:
    driver = _BaseDriverSpy(start_ok=False)
    assert driver.prepare_turn(_FakeHandle(), {"conversation_key": "c1"}, 1.0) is False
    assert len(driver.super_prepare_calls) == 1
    assert driver.lifecycle.drain() == []


def test_prepare_turn_accepts_non_dict_mapping_and_none() -> None:
    driver, handle = _BaseDriverSpy(), _FakeHandle()
    assert driver.prepare_turn(handle, None, 1.0) is True
    assert driver.prepare_turn(handle, MappingProxyType({"conversation_key": "c1"}), 1.0) is True


def test_prepare_turn_resets_late_usage() -> None:
    driver = _BaseDriverSpy()
    driver.last_late_usage = {"total": 5}
    driver.prepare_turn(_FakeHandle(), {"conversation_key": "c1"}, 1.0)
    assert driver.last_late_usage is None


def test_prepare_turn_retires_old_session_best_effort() -> None:
    driver, handle = _StubDriver(), _FakeHandle()
    driver.prepare_turn(handle, {"conversation_key": "c1"}, 5.0)
    assert driver.retire_calls == []
    driver.prepare_turn(handle, {"conversation_key": "c2"}, 5.0)
    assert len(driver.retire_calls) == 1
    assert len(driver.super_prepare_calls) == 2


def test_perform_turn_teardown_retains_without_session_leave() -> None:
    driver, handle = _StubDriver(), _FakeHandle()
    ctx: dict[str, Any] = {"conversation_key": "c1"}
    assert driver.prepare_turn(handle, ctx, 5.0) is True
    assert driver.perform_turn_teardown(handle, ctx, 2.0) is True
    assert driver.teardown_calls == []
    assert driver.lifecycle.invalidate(ctx["_muse_session_key"].handle_id) == ctx["_muse_session_plan"].sid


def test_perform_turn_teardown_falls_back_for_ephemeral_plan() -> None:
    driver, handle = _StubDriver(), _FakeHandle()
    ctx: dict[str, Any] = {"conversation_key": "c1", "new_thread": True}
    driver.prepare_turn(handle, ctx, 5.0)
    assert ctx["_muse_session_plan"].leave_after_turn is True
    assert driver.perform_turn_teardown(handle, ctx, 2.0) is True
    assert driver.teardown_calls == [ctx]


def test_perform_turn_teardown_invalidates_for_zero_canon() -> None:
    driver, handle = _StubDriver(), _FakeHandle()
    ctx: dict[str, Any] = {"conversation_key": "c1"}
    driver.prepare_turn(handle, ctx, 5.0)
    ctx["review_profile"] = "zero_canon"
    assert driver.perform_turn_teardown(handle, ctx, 2.0) is True
    assert driver.teardown_calls == [ctx]
    assert driver.lifecycle.drain() == []


def test_perform_turn_teardown_without_plan_invalidates_handle() -> None:
    driver, handle = _StubDriver(), _FakeHandle()
    driver.prepare_turn(handle, {"conversation_key": "c1"}, 1.0)
    assert driver.perform_turn_teardown(handle, {}, 2.0) is True
    assert driver.lifecycle.drain() == []
    assert driver.perform_turn_teardown(handle, "not-a-mapping", 2.0) is True
    assert driver.teardown_calls == [{}, "not-a-mapping"]


def test_lifecycle_property_exposes_store() -> None:
    assert isinstance(_StubDriver().lifecycle, MuseSessionLifecycleStore)


def test_session_key_and_plan_are_frozen() -> None:
    key, plan = _key(), SessionPlan("s", True, None, True, False)
    with pytest.raises(FrozenInstanceError):
        key.generation = 5  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        plan.sid = "other"  # type: ignore[misc]
