"""Single owner of Muse MSP v1 session lifecycle state (retain / evict / drain)."""

# pyright: reportAny=false, reportExplicitAny=false

from __future__ import annotations

import logging
import threading
import uuid
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.stdio_drivers.muse_codec import uuid7
from adapters.stdio_drivers.muse_driver import MuseMspDriver
from adapters.stdio_drivers.muse_session_start import resolve_model_id
from core.turn_usage import UsageUpdate

_LOG = logging.getLogger(__name__)
_DELTA_ACTION = "delta"
_HANDLE_TOKENS: weakref.WeakKeyDictionary[object, str] = weakref.WeakKeyDictionary()
_HANDLE_LOCK = threading.Lock()
_GEN_WARNED: list[bool] = [False]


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
    evict_old_sid: str | None = None
    leave_after_turn: bool = False
    require_full_prompt: bool = False


def is_zero_canon(ctx: Mapping[str, Any], handle: Any = None) -> bool:
    """Return True when the turn must never retain a session (fail-closed)."""
    return (
        bool(ctx.get("zero_canon"))
        or bool(ctx.get("ephemeral"))
        or ctx.get("review_profile") == "zero_canon"
        or bool(getattr(handle, "ephemeral", False))
    )


def _handle_id(handle: Any) -> str:
    """Stable per-handle identity that is never reused across GC'd objects."""
    for attr in ("slot_id", "handle_id"):
        val = getattr(handle, attr, None)
        if val is not None and str(val):
            return str(val)
    try:
        with _HANDLE_LOCK:
            token = _HANDLE_TOKENS.get(handle)
            if token is None:
                token = uuid.uuid4().hex
                _HANDLE_TOKENS[handle] = token
            return token
    except TypeError:
        return f"obj-{id(handle)}-{getattr(handle, 'pid', None)}"


def _handle_generation(handle: Any) -> int:
    """Return ``generation >= 0``; ``-1`` (never reusable) when missing/invalid."""
    raw = getattr(handle, "generation", None)
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        if not _GEN_WARNED[0]:
            _GEN_WARNED[0] = True
            _LOG.warning("muse handle has invalid generation %r; sessions not retained", raw)
        return -1
    return raw


class MuseSessionLifecycleStore:
    """Single state owner for retained Muse sessions (M-MOD-I4)."""

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[SessionKey, str]] = {}
        self._lock = threading.Lock()

    @property
    def lock(self) -> threading.Lock:
        """Lock guarding lifecycle state and driver in-flight bookkeeping."""
        return self._lock

    def _pop_existing(self, handle_id: str) -> str | None:
        with self._lock:
            old = self._sessions.pop(handle_id, None)
        return old[1] if old is not None else None

    def plan_turn(
        self, key: SessionKey, *, ephemeral: bool, new_thread: bool = False,
        tracker_action: str = "full",
    ) -> SessionPlan:
        """Plan one turn: retain an identical live session or start a fresh one."""
        retainable = not ephemeral and not new_thread and bool(key.conversation_key.strip())
        with self._lock:
            existing = self._sessions.get(key.handle_id)
            if retainable and existing is not None and existing[0] == key and key.generation >= 0:
                return SessionPlan(sid=existing[1], start_new=False, require_full_prompt=False)
            old = self._sessions.pop(key.handle_id, None)
        delta = tracker_action == _DELTA_ACTION
        return SessionPlan(
            sid=uuid7(),
            start_new=True,
            evict_old_sid=old[1] if old is not None else None,
            leave_after_turn=not retainable,
            require_full_prompt=delta,
        )

    def commit_turn(self, key: SessionKey, plan: SessionPlan, *, ok: bool) -> str | None:
        """Store the plan's session for reuse, or return the sid that must be retired."""
        if not ok or plan.leave_after_turn:
            _ = self._pop_existing(key.handle_id)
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
        self._in_flight: dict[str, tuple[SessionKey, SessionPlan, bool]] = {}
        self._tls = threading.local()

    @property
    def lifecycle(self) -> MuseSessionLifecycleStore:
        """Expose the lifecycle store for shutdown drains."""
        return self._lifecycle

    @staticmethod
    def _handle_id(handle: Any) -> str:
        return _handle_id(handle)

    def _build_key(self, handle: Any, ctx: Mapping[str, Any]) -> SessionKey:
        """Derive the session identity for one handle + turn context."""
        conv = "" if ctx.get("ephemeral") else str(ctx.get("conversation_key") or "").strip()
        scope = f"{ctx.get('principal_hash') or ''}|{ctx.get('review_profile') or ''}"
        return SessionKey(
            _handle_id(handle), _handle_generation(handle),
            resolve_model_id(ctx, self._config) or "",
            str(ctx.get("cwd") or ""), scope, conv,
        )

    @staticmethod
    def _as_ctx(turn_context: Any) -> dict[str, Any]:
        if isinstance(turn_context, Mapping):
            return turn_context if isinstance(turn_context, dict) else dict(turn_context)
        return {}

    def _clear_in_flight(self, handle_id: str) -> tuple[SessionKey, SessionPlan, bool] | None:
        with self._lifecycle.lock:
            entry = self._in_flight.pop(handle_id, None)
        self._tls.active = None
        return entry

    def prepare_turn(self, handle: Any, turn_context: Any = None, timeout_s: float = 5.0) -> bool:
        """Retain a live session or evict + ``session/start``; commit only in teardown."""
        self.last_late_usage = None
        ctx = self._as_ctx(turn_context)
        key = self._build_key(handle, ctx)
        stale = self._clear_in_flight(key.handle_id)
        if stale is not None and stale[2]:
            try:
                _ = super().perform_turn_teardown(
                    handle, {**ctx, "_msp_session_id": stale[1].sid}, timeout_s
                )
            except Exception:  # noqa: BLE001 - best effort leave of an aborted session
                _LOG.debug("muse stale session leave failed", exc_info=True)
        plan = self._lifecycle.plan_turn(
            key, ephemeral=is_zero_canon(ctx, handle), new_thread=bool(ctx.get("new_thread")),
            tracker_action=str(ctx.get("tracker_action") or "full"),
        )
        if plan.evict_old_sid:
            _ = super().perform_turn_teardown(
                handle, {**ctx, "_msp_session_id": plan.evict_old_sid}, timeout_s
            )
        if plan.start_new:
            try:
                ok = super().prepare_turn(handle, {**ctx, "_msp_session_id": plan.sid}, timeout_s)
            except BaseException:
                _ = self._lifecycle.invalidate(key.handle_id)
                _ = self._clear_in_flight(key.handle_id)
                raise
            if not ok:
                _ = self._lifecycle.invalidate(key.handle_id)
                _ = self._clear_in_flight(key.handle_id)
                return False
        with self._lifecycle.lock:
            self._in_flight[key.handle_id] = (key, plan, False)
        self._tls.active = (key.handle_id, plan)
        self._last_session_id = plan.sid
        if isinstance(turn_context, dict):
            turn_context["_msp_session_id"] = plan.sid
            turn_context["_muse_handle_id"] = key.handle_id
            turn_context["_muse_require_full_prompt"] = plan.require_full_prompt
        return True

    def encode_turn(self, prompt: str, turn_context: Mapping[str, Any] | None = None) -> bytes:
        """Encode a turn, forcing the full prompt when the session is fresh."""
        active = getattr(self._tls, "active", None)
        plan: SessionPlan | None = active[1] if active else None
        work_ctx: dict[str, Any] = dict(turn_context) if isinstance(turn_context, Mapping) else {}
        if plan is not None:
            work_ctx["_msp_session_id"] = plan.sid
        needs_full = (plan is not None and plan.require_full_prompt) or bool(
            work_ctx.get("_muse_require_full_prompt")
        )
        if needs_full:
            full = work_ctx.get("_full_prompt_fallback")
            if isinstance(full, str) and full:
                prompt = full
            else:
                _LOG.warning("muse_full_prompt_fallback_missing sid=%s", work_ctx.get("_msp_session_id"))
        return super().encode_turn(prompt, work_ctx)

    def abort_turn(self, turn_context: Mapping[str, Any] | None = None, handle: Any = None) -> None:
        """Invalidate now; keep the in-flight entry (marked aborted) for teardown."""
        active = getattr(self._tls, "active", None)
        ctx_hid = turn_context.get("_muse_handle_id") if isinstance(turn_context, Mapping) else None
        handle_id = _handle_id(handle) if handle is not None else (active[0] if active else ctx_hid)
        self._tls.active = None
        if not handle_id:
            return
        _ = self._lifecycle.invalidate(handle_id)
        with self._lifecycle.lock:
            entry = self._in_flight.get(handle_id)
            if entry is not None:
                self._in_flight[handle_id] = (entry[0], entry[1], True)

    def build_cancel_payload(self, *args: Any, **kwargs: Any) -> bytes | None:
        """Evict the in-flight session, then build the base cancel payload."""
        self.abort_turn()
        return super().build_cancel_payload()

    def perform_turn_teardown(self, handle: Any, turn_context: Any, timeout_s: float = 2.0) -> bool:
        """Retain the session only for a successful, retainable turn; else leave it."""
        handle_id = _handle_id(handle)
        entry = self._clear_in_flight(handle_id)
        ctx: Mapping[str, Any] = turn_context if isinstance(turn_context, Mapping) else {}
        if entry is None:
            _ = self._lifecycle.invalidate(handle_id)
            if ctx.get("_msp_session_id"):
                return super().perform_turn_teardown(handle, dict(ctx), timeout_s)
            return False
        key, plan, aborted = entry
        turn_ok = bool(ctx.get("_turn_ok", True))
        if not aborted and turn_ok and not plan.leave_after_turn and not is_zero_canon(ctx, handle):
            _ = self._lifecycle.commit_turn(key, plan, ok=True)
            return True
        _ = self._lifecycle.invalidate(key.handle_id)
        return super().perform_turn_teardown(
            handle, {**ctx, "_msp_session_id": plan.sid}, timeout_s
        )
