"""Deterministic L1 tests for the Muse retention adapter.

No sockets, subprocesses or sleeps. Two repo APIs are used here on the assumption that
their signatures are ``DriverSyncRegistry.register(adapter, *, replace=...)`` and a
no-argument ``MuseSessionLifecycleStore()``.
"""

from __future__ import annotations

import pytest

from adapters.stdio_drivers.muse_retention_adapter import (
    MuseRetentionAdapter,
    build_muse_cursor_observation,
    evaluate_muse_pre_turn_veto,
    register_muse_retention_adapter,
)
from adapters.stdio_drivers.muse_session_lifecycle import MuseSessionLifecycleStore
from core.stdio_resident.retention_config import (
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    RawCursorObservation,
    ResetObservation,
)
from core.stdio_resident.retention_contract import Capability, LifecycleStop

SID = "sess-abc"


class _FakeStore:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._error = error

    def invalidate(self, handle_id: str) -> str | None:
        self.calls.append(handle_id)
        if self._error is not None:
            raise self._error
        return None


def _ctx(
    *,
    zero_canon: bool = False,
    mcp_active: bool = False,
    lifecycle_stop: LifecycleStop | None = None,
) -> DriverTurnContext:
    return DriverTurnContext(
        driver_id="muse",
        ephemeral=False,
        zero_canon=zero_canon,
        mcp_active=mcp_active,
        lifecycle_stop=lifecycle_stop,
    )


def _cursor(
    *,
    session_id: str = SID,
    turn_id: str = "turn-1",
    before: str = f"v18:{SID}:11",
    after: str = f"v18:{SID}:12",
    event: str = "turn/completed",
    history_head_matches: bool = True,
) -> RawCursorObservation:
    return build_muse_cursor_observation(
        session_id=session_id,
        turn_id=turn_id,
        before_cursor=before,
        after_cursor=after,
        terminal_event=event,
        history_head_matches=history_head_matches,
    )


def _reset(
    *,
    old: str = "sess-old",
    new: str = "sess-new",
    ack_ok: bool = True,
    distinct: bool = True,
) -> ResetObservation:
    return ResetObservation(
        driver_id="muse",
        old_resource_id=old,
        new_resource_id=new,
        ack_ok=ack_ok,
        resource_distinct=distinct,
    )


def test_driver_id_is_muse() -> None:
    assert MuseRetentionAdapter().driver_id == "muse"


def test_pre_turn_allows_default_context() -> None:
    assert MuseRetentionAdapter().pre_turn_veto(_ctx()) == PreTurnVeto(True, "muse_default")


def test_pre_turn_rejects_zero_canon() -> None:
    veto = MuseRetentionAdapter().pre_turn_veto(_ctx(zero_canon=True))
    assert veto == PreTurnVeto(False, "zero_canon")


def test_pre_turn_rejects_active_mcp() -> None:
    veto = MuseRetentionAdapter().pre_turn_veto(_ctx(mcp_active=True))
    assert veto == PreTurnVeto(False, "mcp_active_ephemeral_scope")


@pytest.mark.parametrize("stop", list(LifecycleStop))
def test_pre_turn_rejects_every_lifecycle_stop(stop: LifecycleStop) -> None:
    reason = "disconnected" if stop is LifecycleStop.DISCONNECTED else "lifecycle_stop"
    veto = MuseRetentionAdapter().pre_turn_veto(_ctx(lifecycle_stop=stop))
    assert veto == PreTurnVeto(False, reason)


def test_principal_hash_check_is_honoured_and_fails_closed() -> None:
    def _raises() -> bool:
        raise RuntimeError("principal lookup failed")

    missing = PreTurnVeto(False, "missing_principal_hash")
    present = MuseRetentionAdapter(principal_hash_check=lambda: True)
    absent = MuseRetentionAdapter(principal_hash_check=lambda: False)
    broken = MuseRetentionAdapter(principal_hash_check=_raises)
    assert present.pre_turn_veto(_ctx()) == PreTurnVeto(True, "muse_default")
    assert absent.pre_turn_veto(_ctx()) == missing
    assert broken.pre_turn_veto(_ctx()) == missing


@pytest.mark.parametrize("principal_hash", ["", "   "])
def test_f22_missing_principal_hash_is_vetoed(principal_hash: str) -> None:
    veto = evaluate_muse_pre_turn_veto(
        _ctx(), principal_hash=principal_hash, conversation_key="conv-1"
    )
    assert veto == PreTurnVeto(False, "missing_principal_hash")


@pytest.mark.parametrize(
    ("principal_hash", "conversation_key"), [("hash-1", "conv-1"), ("", ""), ("", "  ")]
)
def test_f22_guard_delegates_otherwise(principal_hash: str, conversation_key: str) -> None:
    allowed = evaluate_muse_pre_turn_veto(
        _ctx(), principal_hash=principal_hash, conversation_key=conversation_key
    )
    vetoed = evaluate_muse_pre_turn_veto(
        _ctx(mcp_active=True),
        principal_hash=principal_hash,
        conversation_key=conversation_key,
    )
    assert allowed == PreTurnVeto(True, "muse_default")
    assert vetoed == PreTurnVeto(False, "mcp_active_ephemeral_scope")


def test_capabilities_pass_through_or_drop_to_empty() -> None:
    adapter = MuseRetentionAdapter()
    configured = frozenset(Capability)
    assert adapter.allowed_capabilities(_ctx(), configured) == configured
    blocked = [
        _ctx(zero_canon=True),
        _ctx(mcp_active=True),
        _ctx(lifecycle_stop=LifecycleStop.DISCONNECTED),
    ]
    for ctx in blocked:
        assert adapter.allowed_capabilities(ctx, configured) == frozenset()


@pytest.mark.parametrize("prefix", ["v18", "v99", "opaque"])
def test_cursor_accepts_any_version_prefix(prefix: str) -> None:
    obs = _cursor(before=f"{prefix}:{SID}:11", after=f"{prefix}:{SID}:12")
    assert MuseRetentionAdapter().validate_cursor_observation(obs) == (True, "ok")


def test_cursor_accepts_first_turn_without_before_cursor() -> None:
    obs = _cursor(before="", after=f"v99:{SID}:1")
    assert MuseRetentionAdapter().validate_cursor_observation(obs) == (True, "ok")


@pytest.mark.parametrize(
    ("obs", "reason"),
    [
        (_cursor(session_id=""), "missing_wire_session_id"),
        (_cursor(turn_id=""), "missing_wire_turn_id"),
        (_cursor(after=""), "empty_after_cursor"),
        (_cursor(after="   "), "empty_after_cursor"),
        (_cursor(after="v18:sess-other:12"), "cursor_session_mismatch"),
        (_cursor(after=f"v18:{SID}:11"), "cursor_unchanged"),
    ],
)
def test_cursor_rejections(obs: RawCursorObservation, reason: str) -> None:
    assert MuseRetentionAdapter().validate_cursor_observation(obs) == (False, reason)


@pytest.mark.parametrize("event", ["", "turn/aborted", "turn/failed", "item/completed"])
def test_r5_non_completed_event_is_rejected(event: str) -> None:
    obs = _cursor(event=event)
    assert obs.terminal_confirmed is False
    result = MuseRetentionAdapter().validate_cursor_observation(obs)
    assert result == (False, "terminal_not_confirmed")


def test_reset_accepts_acknowledged_distinct_resource() -> None:
    assert MuseRetentionAdapter().validate_reset_observation(_reset()) == (True, "ok")


@pytest.mark.parametrize(
    ("obs", "reason"),
    [
        (_reset(new=""), "leave_only_reset"),
        (_reset(new="   "), "leave_only_reset"),
        (_reset(ack_ok=False), "reset_not_acknowledged"),
        (_reset(distinct=False), "resource_not_distinct"),
        (_reset(old="same", new="same"), "resource_unchanged"),
    ],
)
def test_reset_rejections(obs: ResetObservation, reason: str) -> None:
    assert MuseRetentionAdapter().validate_reset_observation(obs) == (False, reason)


def test_keep_fresh_only_invalidates_exact_handle() -> None:
    store = _FakeStore()
    assert MuseRetentionAdapter(store).on_keep_fresh_only("handle-1") is True
    assert store.calls == ["handle-1"]


def test_keep_fresh_only_fails_closed_without_store() -> None:
    assert MuseRetentionAdapter().on_keep_fresh_only("handle-1") is False


@pytest.mark.parametrize("handle_id", ["", "   "])
def test_keep_fresh_only_rejects_blank_handle(handle_id: str) -> None:
    store = _FakeStore()
    assert MuseRetentionAdapter(store).on_keep_fresh_only(handle_id) is False
    assert store.calls == []


def test_keep_fresh_only_fails_closed_when_store_raises() -> None:
    store = _FakeStore(error=RuntimeError("store unavailable"))
    assert MuseRetentionAdapter(store).on_keep_fresh_only("handle-1") is False
    assert store.calls == ["handle-1"]


def test_keep_fresh_only_works_with_real_lifecycle_store() -> None:
    adapter = MuseRetentionAdapter(MuseSessionLifecycleStore())
    assert adapter.on_keep_fresh_only("handle-1") is True


def test_register_returns_adapter_wired_to_store() -> None:
    registry = DriverSyncRegistry()
    store = _FakeStore()
    first = register_muse_retention_adapter(registry, lifecycle_store=store)
    second = register_muse_retention_adapter(registry, replace=True)
    assert isinstance(first, MuseRetentionAdapter)
    assert first.on_keep_fresh_only("handle-1") is True
    assert store.calls == ["handle-1"]
    assert second is not first
    assert second.on_keep_fresh_only("handle-1") is False
