"""L1 unit tests for the Codex retention adapter (no I/O, no sleeps)."""

from __future__ import annotations

from typing import cast

import pytest

from adapters.stdio_drivers.codex_retention_adapter import (
    CodexRetentionAdapter,
    build_codex_cursor_observation,
    register_codex_retention_adapter,
)
from core.stdio_resident.retention_config import (
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    RawCursorObservation,
    ResetObservation,
)
from core.stdio_resident.retention_contract import Capability, LifecycleStop

CONFIGURED = frozenset({Capability.RESUMABLE_CURSOR, Capability.FRESH_RESET})
THREAD = "0199-thread-a"
NEW_THREAD = "0199-thread-b"


def _ctx(
    *,
    zero_canon: bool = False,
    ephemeral: bool = False,
    lifecycle_stop: LifecycleStop | None = None,
) -> DriverTurnContext:
    return DriverTurnContext(
        driver_id="codex",
        ephemeral=ephemeral,
        zero_canon=zero_canon,
        mcp_active=False,
        lifecycle_stop=lifecycle_stop,
    )


def _reset(
    *,
    ack_ok: bool = True,
    old: str = THREAD,
    new: str | None = NEW_THREAD,
    distinct: bool = True,
) -> ResetObservation:
    return ResetObservation(
        driver_id="codex",
        old_resource_id=old,
        new_resource_id=cast(str, new),
        ack_ok=ack_ok,
        resource_distinct=distinct,
    )


def _cursor(
    *,
    thread_id: str = THREAD,
    completed: str = "T2",
    turns: tuple[str, ...] = ("T2", "T1"),
    status: str = "completed",
    previous: str = "T1",
) -> RawCursorObservation:
    return build_codex_cursor_observation(
        thread_id=thread_id,
        completed_turn_id=completed,
        turn_ids_newest_first=turns,
        terminal_status=status,
        previous_cursor=previous,
    )


@pytest.fixture
def adapter() -> CodexRetentionAdapter:
    return CodexRetentionAdapter()


def test_normal_turn_returns_explicit_allow(adapter: CodexRetentionAdapter) -> None:
    veto = adapter.pre_turn_veto(_ctx())
    assert isinstance(veto, PreTurnVeto)
    assert veto.allowed is True
    assert veto.reason == "codex_default"


def test_zero_canon_vetoes_and_clears_capabilities(adapter: CodexRetentionAdapter) -> None:
    ctx = _ctx(zero_canon=True, lifecycle_stop=LifecycleStop.DISCONNECTED)
    veto = adapter.pre_turn_veto(ctx)
    assert (veto.allowed, veto.reason) == (False, "zero_canon")
    assert adapter.allowed_capabilities(_ctx(zero_canon=True), CONFIGURED) == frozenset()


@pytest.mark.parametrize("stop", list(LifecycleStop))
def test_lifecycle_stop_vetoes_and_clears_capabilities(
    adapter: CodexRetentionAdapter, stop: LifecycleStop
) -> None:
    ctx = _ctx(lifecycle_stop=stop)
    expected = "disconnected" if stop is LifecycleStop.DISCONNECTED else "lifecycle_stop"
    veto = adapter.pre_turn_veto(ctx)
    assert (veto.allowed, veto.reason) == (False, expected)
    assert adapter.allowed_capabilities(ctx, CONFIGURED) == frozenset()


def test_ephemeral_strips_only_resumable_cursor(adapter: CodexRetentionAdapter) -> None:
    caps = adapter.allowed_capabilities(_ctx(ephemeral=True), CONFIGURED)
    assert caps == frozenset({Capability.FRESH_RESET})


def test_non_ephemeral_returns_configured_without_widening(
    adapter: CodexRetentionAdapter,
) -> None:
    assert adapter.allowed_capabilities(_ctx(), CONFIGURED) == CONFIGURED
    assert adapter.allowed_capabilities(_ctx(), frozenset()) == frozenset()


@pytest.mark.parametrize("previous", ["", "T1"])
def test_valid_cursor_is_accepted(adapter: CodexRetentionAdapter, previous: str) -> None:
    obs = _cursor(previous=previous)
    assert obs.after_cursor == "T2"
    assert obs.before_cursor == previous
    assert adapter.validate_cursor_observation(obs) == (True, "ok")


def test_completed_turn_not_at_head_is_rejected(adapter: CodexRetentionAdapter) -> None:
    obs = _cursor(completed="T1", turns=("T2", "T1"), previous="")
    assert obs.history_head_matches is False
    assert obs.after_cursor == ""
    assert adapter.validate_cursor_observation(obs)[0] is False


def test_head_mismatch_is_rejected_even_with_cursor(adapter: CodexRetentionAdapter) -> None:
    obs = RawCursorObservation(
        driver_id="codex",
        wire_session_id=THREAD,
        wire_turn_id="T1",
        before_cursor="",
        after_cursor="T2",
        terminal_confirmed=True,
        history_head_matches=False,
        source="rpc",
    )
    assert adapter.validate_cursor_observation(obs) == (False, "history_head_mismatch")


def test_empty_history_is_rejected(adapter: CodexRetentionAdapter) -> None:
    obs = _cursor(turns=())
    assert obs.history_head_matches is False
    assert adapter.validate_cursor_observation(obs) == (False, "empty_after_cursor")


@pytest.mark.parametrize("status", ["failed", "interrupted", "inProgress", "Completed", ""])
def test_non_completed_status_is_rejected(
    adapter: CodexRetentionAdapter, status: str
) -> None:
    obs = _cursor(status=status)
    assert obs.terminal_confirmed is False
    assert adapter.validate_cursor_observation(obs) == (False, "terminal_not_confirmed")


def test_empty_wire_ids_are_rejected(adapter: CodexRetentionAdapter) -> None:
    no_thread = _cursor(thread_id="")
    no_turn = _cursor(completed="", turns=("",))
    assert adapter.validate_cursor_observation(no_thread) == (False, "empty_wire_session_id")
    assert adapter.validate_cursor_observation(no_turn) == (False, "empty_wire_turn_id")


def test_unchanged_cursor_is_rejected(adapter: CodexRetentionAdapter) -> None:
    obs = _cursor(previous="T2")
    assert adapter.validate_cursor_observation(obs) == (False, "cursor_not_advanced")


def test_valid_reset_is_accepted(adapter: CodexRetentionAdapter) -> None:
    assert adapter.validate_reset_observation(_reset()) == (True, "ok")


@pytest.mark.parametrize(
    "new_id", [None, "", "  ", THREAD, "th-1", "TH-abc", "probe", "PROBE"]
)
def test_reset_rejects_bad_new_ids(
    adapter: CodexRetentionAdapter, new_id: str | None
) -> None:
    assert adapter.validate_reset_observation(_reset(new=new_id))[0] is False


def test_reset_requires_ack_and_distinct_flag(adapter: CodexRetentionAdapter) -> None:
    no_ack = adapter.validate_reset_observation(_reset(ack_ok=False))
    not_distinct = adapter.validate_reset_observation(_reset(distinct=False))
    assert no_ack == (False, "reset_not_acknowledged")
    assert not_distinct == (False, "resource_not_distinct")


def test_keep_fresh_only_fails_closed_without_callback(
    adapter: CodexRetentionAdapter,
) -> None:
    assert adapter.on_keep_fresh_only("handle-1") is False


@pytest.mark.parametrize("result", [True, False])
def test_keep_fresh_only_delegates_to_callback(result: bool) -> None:
    calls: list[str] = []

    def callback(handle_id: str) -> bool:
        calls.append(handle_id)
        return result

    adapter = CodexRetentionAdapter(reset_affinity_cb=callback)
    assert adapter.on_keep_fresh_only("handle-1") is result
    assert calls == ["handle-1"]


def test_registration_and_replace_in_registry() -> None:
    registry = DriverSyncRegistry()
    first = register_codex_retention_adapter(registry)
    assert first.driver_id == "codex"
    assert registry.get("codex") is first

    second = register_codex_retention_adapter(
        registry, replace=True, reset_affinity_cb=lambda _handle_id: True
    )
    assert registry.get("codex") is second
    assert second.on_keep_fresh_only("handle-1") is True


def test_thread_revert_is_not_exposed() -> None:
    assert not any("revert" in name.lower() for name in dir(CodexRetentionAdapter))
