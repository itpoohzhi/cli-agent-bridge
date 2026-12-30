"""Muse retention adapter: DriverSyncPort policy for the resident stdio lane.

Pure policy only. Permit state stays in ``MuseSessionLifecycleStore``; this module
holds a reference to that store and never keeps a second copy of its state.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, Protocol

from core.stdio_resident.retention_config import (
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    RawCursorObservation,
    ResetObservation,
)
from core.stdio_resident.retention_contract import Capability, LifecycleStop

MUSE_DRIVER_ID: Final[str] = "muse"
TERMINAL_EVENT: Final[str] = "turn/completed"


class _InvalidatableStore(Protocol):
    """Structural view of ``MuseSessionLifecycleStore``."""

    def invalidate(self, handle_id: str) -> str | None: ...


class MuseRetentionAdapter:
    """Fail-closed retention policy for the Muse driver."""

    driver_id: str = MUSE_DRIVER_ID

    def __init__(
        self,
        lifecycle_store: _InvalidatableStore | None = None,
        *,
        principal_hash_check: Callable[[], bool] | None = None,
    ) -> None:
        self._lifecycle_store = lifecycle_store
        self._principal_hash_check = principal_hash_check

    def pre_turn_veto(self, ctx: DriverTurnContext) -> PreTurnVeto:
        if ctx.zero_canon:
            return PreTurnVeto(False, "zero_canon")
        if ctx.mcp_active:
            # Fail closed until a persistent MCP scope is proven.
            return PreTurnVeto(False, "mcp_active_ephemeral_scope")
        if ctx.lifecycle_stop is LifecycleStop.DISCONNECTED:
            return PreTurnVeto(False, "disconnected")
        if ctx.lifecycle_stop is not None:
            return PreTurnVeto(False, "lifecycle_stop")
        if not self._principal_hash_present():
            return PreTurnVeto(False, "missing_principal_hash")
        return PreTurnVeto(True, "muse_default")

    def allowed_capabilities(
        self, ctx: DriverTurnContext, configured: frozenset[Capability]
    ) -> frozenset[Capability]:
        if (
            ctx.zero_canon
            or ctx.mcp_active
            or ctx.lifecycle_stop is not None
            or not self._principal_hash_present()
        ):
            return frozenset()
        return configured

    def validate_cursor_observation(self, obs: RawCursorObservation) -> tuple[bool, str]:
        """Bind an opaque cursor to its session without assuming a version prefix."""
        if obs.driver_id != MUSE_DRIVER_ID:
            return False, "driver_mismatch"
        if not obs.wire_session_id.strip():
            return False, "missing_wire_session_id"
        if not obs.wire_turn_id.strip():
            return False, "missing_wire_turn_id"
        if not obs.after_cursor.strip():
            return False, "empty_after_cursor"
        if obs.terminal_confirmed is not True:
            return False, "terminal_not_confirmed"
        if obs.history_head_matches is not True:
            return False, "history_head_mismatch"
        if obs.wire_session_id not in obs.after_cursor:
            return False, "cursor_session_mismatch"
        if obs.after_cursor == obs.before_cursor:
            return False, "cursor_unchanged"
        return True, "ok"

    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]:
        """Accept only an acknowledged reset onto a new, distinct resource."""
        if obs.driver_id != MUSE_DRIVER_ID:
            return False, "driver_mismatch"
        if obs.ack_ok is not True:
            return False, "reset_not_acknowledged"
        if not obs.new_resource_id.strip():
            return False, "leave_only_reset"
        if obs.resource_distinct is not True:
            return False, "resource_not_distinct"
        if obs.new_resource_id == obs.old_resource_id:
            return False, "resource_unchanged"
        return True, "ok"

    def on_keep_fresh_only(self, handle_id: str) -> bool:
        """Invalidate the existing permit; ``False`` tells the caller to retire."""
        if self._lifecycle_store is None or not handle_id.strip():
            return False
        try:
            self._lifecycle_store.invalidate(handle_id)
        except Exception:  # noqa: BLE001 - any store failure must fail closed
            return False
        return True

    def _principal_hash_present(self) -> bool:
        if self._principal_hash_check is None:
            return True
        try:
            return self._principal_hash_check() is True
        except Exception:  # noqa: BLE001 - an unprovable principal is a missing one
            return False


def build_muse_cursor_observation(
    *,
    session_id: str,
    turn_id: str,
    before_cursor: str,
    after_cursor: str,
    terminal_event: str,
    history_head_matches: bool = False,
) -> RawCursorObservation:
    """Build an observation; only ``turn/completed`` confirms the terminal."""
    return RawCursorObservation(
        driver_id=MUSE_DRIVER_ID,
        wire_session_id=session_id,
        wire_turn_id=turn_id,
        before_cursor=before_cursor,
        after_cursor=after_cursor,
        terminal_confirmed=terminal_event == TERMINAL_EVENT,
        history_head_matches=history_head_matches,
    )


def evaluate_muse_pre_turn_veto(
    ctx: DriverTurnContext, *, principal_hash: str, conversation_key: str
) -> PreTurnVeto:
    """[F-22] Veto a keyed conversation that carries no principal hash."""
    if conversation_key.strip() and not principal_hash.strip():
        return PreTurnVeto(False, "missing_principal_hash")
    return MuseRetentionAdapter().pre_turn_veto(ctx)


def register_muse_retention_adapter(
    registry: DriverSyncRegistry,
    *,
    lifecycle_store: _InvalidatableStore | None = None,
    principal_hash_check: Callable[[], bool] | None = None,
    replace: bool = False,
) -> MuseRetentionAdapter:
    """Create the adapter, register it and return it."""
    adapter = MuseRetentionAdapter(
        lifecycle_store, principal_hash_check=principal_hash_check
    )
    registry.register(adapter, replace=replace)
    return adapter
