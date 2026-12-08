"""Reusable ACP session cache for the Qoder stdio driver (M-MOD-I4 owner)."""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_MAX_CACHED_SESSIONS = 128
_ANON_SESSION_CREDITS_KEY = "__anon__"


@dataclass(frozen=True)
class QoderSessionState:
    """Configured ACP session remembered for one resident process handle."""

    session_id: str
    model_id: str
    mapped_effort: str | None
    eff_cwd: str
    is_zero_canon: bool
    mcp_url: str = ""
    tool_schemas_digest: str = ""

    def matches_fingerprint(self, fp: tuple[str, str | None, str, str, str]) -> bool:
        """True when this cached state still matches the requested turn fingerprint."""
        return (self.model_id, self.mapped_effort, self.eff_cwd, self.mcp_url, self.tool_schemas_digest) == fp


_QoderSessionState = QoderSessionState


class QoderSessionStore:
    """Single owner of cached session states, turn credits and their lock."""

    def __init__(self) -> None:
        self._sessions: dict[tuple[int, int | None], QoderSessionState] = {}
        self._session_credits: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def session_key(handle: Any) -> tuple[int, int | None]:
        """Stable identity for a resident process handle ([F-19])."""
        return id(handle), getattr(handle, "pid", None)

    def get(self, handle: Any) -> QoderSessionState | None:
        with self._lock:
            return self._sessions.get(self.session_key(handle))

    def store(self, handle: Any, state: QoderSessionState) -> None:
        key = self.session_key(handle)
        with self._lock:
            self._sessions.pop(key, None)
            self._sessions[key] = state
            while len(self._sessions) > _MAX_CACHED_SESSIONS:
                self._sessions.pop(next(iter(self._sessions)))

    def evict(self, handle: Any) -> None:
        with self._lock:
            self._sessions.pop(self.session_key(handle), None)

    def record_turn_credits(self, quota: Mapping[str, Any], active_sid: str | None) -> float | None:
        """Compute the credit delta for a quota while protecting active sessions."""
        raw = quota.get("total_credits")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        total = float(raw)
        if not math.isfinite(total) or total < 0.0:
            return None
        with self._lock:
            sid = active_sid or _ANON_SESSION_CREDITS_KEY
            prev = self._session_credits.get(sid, 0.0)
            delta = round(total - prev, 10) if total >= prev else total
            self._session_credits.pop(sid, None)
            self._session_credits[sid] = total
            if len(self._session_credits) > _MAX_CACHED_SESSIONS:
                protected_sids = {st.session_id for st in self._sessions.values()}
                protected_sids.add(sid)
                if active_sid:
                    protected_sids.add(active_sid)
                while len(self._session_credits) > _MAX_CACHED_SESSIONS:
                    victim = next((k for k in self._session_credits if k not in protected_sids), None)
                    if victim is None:
                        break
                    self._session_credits.pop(victim, None)
        return delta

    @property
    def sessions(self) -> dict[tuple[int, int | None], QoderSessionState]:
        return self._sessions

    @property
    def session_credits(self) -> dict[str, float]:
        return self._session_credits

    @property
    def lock(self) -> threading.Lock:
        return self._lock
