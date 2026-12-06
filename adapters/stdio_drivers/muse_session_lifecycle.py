"""Single owner of Muse MSP v1 session lifecycle state (retain / retire / drain)."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.stdio_drivers.muse_codec import build_session_leave_msg, uuid7
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_start import is_zero_canon, resolve_model_id
from core.turn_usage import UsageUpdate

_DELTA_ACTION = "delta"


@dataclass(frozen=True)
class SessionKey:
    """Identity of one resident handle's reusable session."""

    handle_id: str
    generation: int
    model_id: str
    eff_cwd: str
    scope_key: str
    conversation_key: str


@dataclass(frozen=True)
class SessionPlan:
    """Decision for one turn: which sid to use and whether to retain it."""

    sid: str
    start_new: bool
    retire_sid: str | None
    leave_after_turn: bool
    require_full_prompt: bool


class MuseSessionLifecycleStore:
    """Single state owner for retained Muse sessions (M-MOD-I4)."""

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[SessionKey, str]] = {}
        self._lock = threading.Lock()

    def _pop_existing(self, handle_id: str) -> str | None:
        with self._lock:
            old = self._sessions.pop(handle_id, None)
        return old[1] if old is not None else None

    def plan_turn(
        self,
        key: SessionKey,
        *,
        zero_canon: bool,
        new_thread: bool,
        tracker_action: str = "full",
    ) -> SessionPlan:
        """Plan one turn: retain an identical live session or start a fresh one."""
        if zero_canon or new_thread or not key.conversation_key.strip():
            return self._plan_ephemeral(key, zero_canon, new_thread, tracker_action)
        existing = self._sessions.get(key.handle_id)
        if existing is not None and existing[0] == key and key.generation > 0:
            return SessionPlan(
                sid=existing[1],
                start_new=False,
                retire_sid=None,
                leave_after_turn=False,
                require_full_prompt=False,
            )
        return SessionPlan(
            sid=uuid7(),
            start_new=True,
            retire_sid=self._pop_existing(key.handle_id),
            leave_after_turn=False,
            require_full_prompt=tracker_action == _DELTA_ACTION,
        )

    def _plan_ephemeral(
        self, key: SessionKey, zero_canon: bool, new_thread: bool, tracker_action: str
    ) -> SessionPlan:
        req_full = not zero_canon and not new_thread and tracker_action == _DELTA_ACTION
        return SessionPlan(
            sid=uuid7(),
            start_new=True,
            retire_sid=self._pop_existing(key.handle_id),
            leave_after_turn=True,
            require_full_prompt=req_full,
        )

    def commit_turn(self, key: SessionKey, plan: SessionPlan, *, ok: bool) -> str | None:
        """Store the plan's session for reuse, or return the sid that must be retired."""
        if not ok or plan.leave_after_turn:
            self._pop_existing(key.handle_id)
            return plan.sid
        with self._lock:
            self._sessions[key.handle_id] = (key, plan.sid)
        return None

    def invalidate(self, handle_id: str) -> str | None:
        """Drop the retained session for ``handle_id`` and return its sid."""
        return self._pop_existing(handle_id)

    def drain(self) -> list[str]:
        """Drop every retained session and return all sids."""
        with self._lock:
            sids = [entry[1] for entry in self._sessions.values()]
            self._sessions.clear()
        return sids


def select_final_usage(
    terminal: UsageUpdate | None, late: Sequence[UsageUpdate]
) -> UsageUpdate | None:
    """Return the last cumulative ``UsageUpdate``; never sum cumulative counters."""
    if late:
        return late[-1]
    return terminal


class MuseRetainingDriver(MuseMspDriver):
    """Muse MSP v1 driver that retains sessions across multi-turn conversations."""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        self._lifecycle = MuseSessionLifecycleStore()

    @property
    def lifecycle(self) -> MuseSessionLifecycleStore:
        """Expose the lifecycle store for shutdown drains."""
        return self._lifecycle

    @staticmethod
    def _handle_id(handle: Any) -> str:
        return f"{id(handle)}:{getattr(handle, 'pid', None)}"

    def _build_key(self, handle: Any, ctx: Mapping[str, Any]) -> SessionKey:
        """Derive the session identity for one handle + turn context."""
        conv = "" if ctx.get("ephemeral") else str(ctx.get("conversation_key") or "").strip()
        scope = f"{ctx.get('principal_hash') or ''}|{ctx.get('review_profile') or ''}"
        return SessionKey(
            self._handle_id(handle),
            int(getattr(handle, "generation", 0) or 0),
            resolve_model_id(ctx, self._config) or "",
            str(ctx.get("cwd") or ""),
            scope,
            conv,
        )

    @staticmethod
    def _as_ctx(turn_context: Any) -> dict[str, Any]:
        if isinstance(turn_context, dict):
            return turn_context
        if isinstance(turn_context, Mapping):
            return dict(turn_context)
        return {}

    def _retire_old_session(self, handle: Any, retire_sid: str, timeout_s: float) -> None:
        """Best-effort ``session/leave`` for the session being replaced."""
        rid = self._allocate_id()
        payload = build_session_leave_msg(retire_sid, uuid7(), request_id=rid)
        try:
            self._send_and_wait_ack(
                handle, payload, lambda p: self._is_teardown_ack(p, rid), min(timeout_s, 2.0)
            )
        except (OSError, ValueError, RuntimeError):
            return

    def prepare_turn(self, handle: Any, turn_context: Any = None, timeout_s: float = 10.0) -> bool:
        """Retain a live session, or retire the old one and run ``session/start``."""
        self.last_late_usage = None
        ctx = self._as_ctx(turn_context)
        key = self._build_key(handle, ctx)
        plan = self._lifecycle.plan_turn(
            key,
            zero_canon=is_zero_canon(ctx),
            new_thread=bool(ctx.get("new_thread")),
            tracker_action=str(ctx.get("tracker_action") or "full"),
        )
        if plan.retire_sid:
            self._retire_old_session(handle, plan.retire_sid, timeout_s)
        ctx["_msp_session_id"] = plan.sid
        ctx["_muse_session_plan"] = plan
        ctx["_muse_session_key"] = key
        self._last_session_id = plan.sid
        if not plan.start_new:
            return True
        ok = super().prepare_turn(handle, ctx, timeout_s)
        self._lifecycle.commit_turn(key, plan, ok=ok)
        return ok

    def perform_turn_teardown(self, handle: Any, turn_context: Any, timeout_s: float = 2.0) -> bool:
        """Skip ``session/leave`` when the session must be retained for the next turn."""
        ctx = turn_context if isinstance(turn_context, Mapping) else {}
        plan = ctx.get("_muse_session_plan")
        key = ctx.get("_muse_session_key")
        if (
            isinstance(plan, SessionPlan)
            and isinstance(key, SessionKey)
            and not plan.leave_after_turn
            and not is_zero_canon(ctx)
        ):
            self._lifecycle.commit_turn(key, plan, ok=True)
            return True
        self._lifecycle.invalidate(self._handle_id(handle))
        return super().perform_turn_teardown(handle, turn_context, timeout_s)
