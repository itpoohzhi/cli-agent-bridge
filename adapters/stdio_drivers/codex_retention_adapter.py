"""Codex retention adapter: fail-closed ``DriverSyncPort`` policy for ``codex``.

Pure policy only: no sockets, subprocesses or sleeps.

* CLM-03 / OPEN-03: ephemeral threads reject ``thread/turns/list`` (-32600), so
  they can never advertise ``RESUMABLE_CURSOR``.
* D-S2-08: ``pre_turn_veto`` always returns an explicit ``PreTurnVeto``.
* OPEN-02: without an injected eviction callback, keep-fresh-only fails closed.
* OPEN-08: ``thread/revert`` is deferred and is not a cursor-minting operation.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal

from core.stdio_resident.retention_config import (
    DriverSyncRegistry,
    DriverTurnContext,
    PreTurnVeto,
    RawCursorObservation,
    ResetObservation,
)
from core.stdio_resident.retention_contract import Capability, LifecycleStop

__all__ = [
    "CodexRetentionAdapter",
    "build_codex_cursor_observation",
    "register_codex_retention_adapter",
]

ResetAffinityCallback = Callable[[str], bool]

_DRIVER_ID = "codex"
_TERMINAL_OK_STATUSES: frozenset[str] = frozenset({"completed"})
_PLACEHOLDER_ID = "probe"
_PLACEHOLDER_PREFIX = "th-"


def _is_blank(value: str | None) -> bool:
    return value is None or not value.strip()


def _is_placeholder_id(value: str) -> bool:
    """Match the probe/placeholder IDs rejected by ``core/zc_admission.py``."""
    lowered = value.strip().lower()
    return lowered == _PLACEHOLDER_ID or lowered.startswith(_PLACEHOLDER_PREFIX)


class CodexRetentionAdapter:
    """``DriverSyncPort`` implementation for the Codex stdio driver."""

    driver_id: str = _DRIVER_ID

    def __init__(self, *, reset_affinity_cb: ResetAffinityCallback | None = None) -> None:
        self._reset_affinity_cb = reset_affinity_cb

    def pre_turn_veto(self, ctx: DriverTurnContext) -> PreTurnVeto:
        """Return an explicit decision for every turn, never ``None``."""
        if ctx.zero_canon:
            return PreTurnVeto(allowed=False, reason="zero_canon")
        if ctx.lifecycle_stop is LifecycleStop.DISCONNECTED:
            return PreTurnVeto(allowed=False, reason="disconnected")
        if ctx.lifecycle_stop is not None:
            return PreTurnVeto(allowed=False, reason="lifecycle_stop")
        return PreTurnVeto(allowed=True, reason="codex_default")

    def allowed_capabilities(
        self, ctx: DriverTurnContext, configured: frozenset[Capability]
    ) -> frozenset[Capability]:
        """Narrow ``configured``; this method never adds a capability."""
        if ctx.zero_canon or ctx.lifecycle_stop is not None:
            return frozenset()
        if ctx.ephemeral:
            return configured - {Capability.RESUMABLE_CURSOR}
        return configured

    def validate_cursor_observation(self, obs: RawCursorObservation) -> tuple[bool, str]:
        """Accept only a confirmed, advancing cursor at the head of history."""
        if obs.driver_id.strip().lower() != _DRIVER_ID:
            return False, "driver_mismatch"
        if _is_blank(obs.wire_session_id):
            return False, "empty_wire_session_id"
        if _is_placeholder_id(obs.wire_session_id):
            return False, "placeholder_session_id"
        if _is_blank(obs.wire_turn_id):
            return False, "empty_wire_turn_id"
        if _is_blank(obs.after_cursor):
            return False, "empty_after_cursor"
        if obs.terminal_confirmed is not True:
            return False, "terminal_not_confirmed"
        if obs.history_head_matches is not True:
            return False, "history_head_mismatch"
        if obs.before_cursor and obs.after_cursor == obs.before_cursor:
            return False, "cursor_not_advanced"
        return True, "ok"

    def validate_reset_observation(self, obs: ResetObservation) -> tuple[bool, str]:
        """Accept only an acknowledged reset onto a real, distinct thread."""
        if obs.driver_id.strip().lower() != _DRIVER_ID:
            return False, "driver_mismatch"
        if obs.ack_ok is not True:
            return False, "reset_not_acknowledged"
        new_id: str | None = obs.new_resource_id
        if new_id is None or _is_blank(new_id):
            return False, "empty_new_resource_id"
        if _is_placeholder_id(new_id):
            return False, "placeholder_resource_id"
        if obs.resource_distinct is not True or new_id == obs.old_resource_id:
            return False, "resource_not_distinct"
        return True, "ok"

    def on_keep_fresh_only(self, handle_id: str) -> bool:
        """Delegate affinity reset; ``False`` (retire) when none is wired."""
        if self._reset_affinity_cb is None:
            return False
        return self._reset_affinity_cb(handle_id)


def build_codex_cursor_observation(
    *,
    thread_id: str,
    completed_turn_id: str,
    turn_ids_newest_first: Sequence[str],
    terminal_status: str,
    previous_cursor: str = "",
    source: Literal["passive", "rpc"] = "passive",
) -> RawCursorObservation:
    """Build a cursor observation from newest-first ``thread/turns/list`` IDs."""
    head_matches = (
        bool(turn_ids_newest_first) and turn_ids_newest_first[0] == completed_turn_id
    )
    return RawCursorObservation(
        driver_id=_DRIVER_ID,
        wire_session_id=thread_id,
        wire_turn_id=completed_turn_id,
        before_cursor=previous_cursor,
        after_cursor=turn_ids_newest_first[0] if head_matches else "",
        terminal_confirmed=terminal_status in _TERMINAL_OK_STATUSES,
        history_head_matches=head_matches,
        source=source,
    )


def register_codex_retention_adapter(
    registry: DriverSyncRegistry,
    *,
    replace: bool = False,
    reset_affinity_cb: ResetAffinityCallback | None = None,
) -> CodexRetentionAdapter:
    """Create the adapter, register it, and return the registered instance."""
    adapter = CodexRetentionAdapter(reset_affinity_cb=reset_affinity_cb)
    registry.register(adapter, replace=replace)
    return adapter
