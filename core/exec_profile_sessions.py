"""Владение разрешениями хода и ограниченная сериализация по cwd."""

from __future__ import annotations

import math
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Literal, final

from core.exec_profile_types import ERR_EXEC_BUSY, ExecPlan
from core.stdio_resident.resident_poll_slice import resolve_poll_slice_s

type LeasePhase = Literal["AUTHORIZED", "POSSIBLE_EFFECT", "COMPLETED", "CANCELLED", "UNKNOWN"]


class ExecBusyError(RuntimeError):
    """Очередь или лимит разрешений исчерпаны до исполнения."""


@dataclass(frozen=True, slots=True, eq=False)
class ExecTurnLease:
    plan: ExecPlan
    owner_registry_id: int
    lease_id: str = field(default_factory=lambda: secrets.token_hex(16), init=False)
    ticket_token: str = field(default_factory=lambda: secrets.token_hex(16), init=False, repr=False)
    created_at: float = field(default_factory=time.monotonic, init=False)
    _phase: LeasePhase = field(default="AUTHORIZED", init=False)
    _cancel: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _revoked: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _cwd_lock_acquired: bool = field(default=False, init=False, repr=False)

    def mark_possible_effect(self) -> bool:
        with self._lock:
            if self._phase != "AUTHORIZED" or self._revoked or self._cancel.is_set():
                return False
            object.__setattr__(self, "_phase", "POSSIBLE_EFFECT")
            return True

    def mark_completed(self) -> None:
        with self._lock:
            if self._phase == "POSSIBLE_EFFECT":
                object.__setattr__(self, "_phase", "UNKNOWN" if self._revoked else "COMPLETED")

    def mark_unknown(self) -> None:
        with self._lock:
            if self._phase == "POSSIBLE_EFFECT":
                object.__setattr__(self, "_phase", "UNKNOWN")

    def mark_cancelled(self) -> None:
        with self._lock:
            self._cancel.set()
            if self._phase in ("AUTHORIZED", "POSSIBLE_EFFECT"):
                phase = "UNKNOWN" if self._phase == "POSSIBLE_EFFECT" else "CANCELLED"
                object.__setattr__(self, "_phase", phase)

    def request_cancel(self, reason: str = "") -> None:
        """Причина не сохраняется: она может содержать недоверенные данные."""
        del reason
        with self._lock:
            self._cancel.set()
            object.__setattr__(self, "_revoked", True)

    @property
    def phase(self) -> LeasePhase:
        with self._lock:
            return self._phase

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    @property
    def revoked(self) -> bool:
        with self._lock:
            return self._revoked

    @property
    def possible_effect_reached(self) -> bool:
        return self.phase in ("POSSIBLE_EFFECT", "UNKNOWN", "COMPLETED")

    @property
    def can_replay(self) -> bool:
        with self._lock:
            return self._phase == "AUTHORIZED" and not self._revoked and not self._cancel.is_set()


@dataclass(frozen=True, slots=True)
class _CwdGate:
    held: str | None = None
    waiters: int = 0


@final
class ExecSessionRegistry:
    """Единственный владелец tickets, очередей cwd и эпохи отзыва."""

    def __init__(
        self,
        *,
        max_active_leases: int = 40,
        max_cwd_waiters: int = 40,
        cwd_wait_timeout_s: float = 30.0,
    ) -> None:
        if max_active_leases <= 0 or max_cwd_waiters < 0:
            raise ValueError(ERR_EXEC_BUSY)
        if not math.isfinite(cwd_wait_timeout_s) or cwd_wait_timeout_s < 0:
            raise ValueError(ERR_EXEC_BUSY)
        self._max_active_leases = max_active_leases
        self._max_cwd_waiters = max_cwd_waiters
        self._cwd_wait_timeout_s = cwd_wait_timeout_s
        self._leases: dict[str, ExecTurnLease] = {}
        self._cwd_locks: dict[str, _CwdGate] = {}
        self._revocation_epoch = 0
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)

    def acquire(
        self,
        plan: ExecPlan,
        *,
        wait_timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ExecTurnLease:
        timeout = self._cwd_wait_timeout_s if wait_timeout_s is None else wait_timeout_s
        if not math.isfinite(timeout) or timeout < 0:
            raise ExecBusyError(ERR_EXEC_BUSY)
        with self._changed:
            if len(self._leases) >= self._max_active_leases:
                raise ExecBusyError(ERR_EXEC_BUSY)
            lease = ExecTurnLease(plan, id(self))
            self._leases[lease.lease_id] = lease
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise ExecBusyError(ERR_EXEC_BUSY)
                if plan.requires_cwd_lock and plan.canonical_cwd:
                    self._acquire_cwd(lease, timeout, cancel_event)
                return lease
            except BaseException:
                self._release_locked(lease)
                raise

    def _acquire_cwd(
        self, lease: ExecTurnLease, timeout: float, cancel_event: threading.Event | None
    ) -> None:
        cwd = lease.plan.canonical_cwd
        assert cwd is not None
        gate = self._cwd_locks.get(cwd, _CwdGate())
        if gate.held and gate.waiters >= self._max_cwd_waiters:
            raise ExecBusyError(ERR_EXEC_BUSY)
        self._cwd_locks[cwd] = replace(gate, waiters=gate.waiters + 1)
        deadline = time.monotonic() + timeout
        try:
            self._wait_cwd(lease, deadline, cancel_event)
            self._cwd_locks[cwd] = replace(self._cwd_locks[cwd], held=lease.lease_id)
            object.__setattr__(lease, "_cwd_lock_acquired", True)
        finally:
            gate = self._cwd_locks[cwd]
            self._cwd_locks[cwd] = replace(gate, waiters=gate.waiters - 1)
            self._prune_gate(cwd)

    def _wait_cwd(
        self,
        lease: ExecTurnLease,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> None:
        cwd = lease.plan.canonical_cwd
        assert cwd is not None
        while True:
            if lease.cancelled or (cancel_event is not None and cancel_event.is_set()):
                raise ExecBusyError(ERR_EXEC_BUSY)
            if not self._cwd_locks[cwd].held:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExecBusyError(ERR_EXEC_BUSY)
            _ = self._changed.wait(min(remaining, resolve_poll_slice_s()))

    def verify_ticket(
        self,
        lease: ExecTurnLease,
        current_generation: int,
        *,
        feature_enabled: bool = True,
    ) -> bool:
        with self._lock:
            registered = self._leases.get(lease.lease_id)
            return (
                registered is lease
                and lease.owner_registry_id == id(self)
                and secrets.compare_digest(registered.ticket_token, lease.ticket_token)
                and feature_enabled
                and not lease.revoked
                and not lease.cancelled
                and lease.plan.config_generation == current_generation
                and lease.phase in ("AUTHORIZED", "POSSIBLE_EFFECT")
            )

    def revoke_all(self, reason: str = "revoked") -> int:
        return self._revoke(None, reason)

    def revoke_stale(self, current_generation: int, reason: str = "generation_changed") -> int:
        return self._revoke(current_generation, reason)

    def _revoke(self, generation: int | None, reason: str) -> int:
        with self._changed:
            self._revocation_epoch += 1
            leases = tuple(
                lease
                for lease in self._leases.values()
                if generation is None or lease.plan.config_generation != generation
            )
            for lease in leases:
                lease.request_cancel(reason)
            self._changed.notify_all()
            return len(leases)

    def release(self, lease: ExecTurnLease) -> None:
        with self._changed:
            if self._leases.get(lease.lease_id) is lease:
                self._release_locked(lease)

    def _release_locked(self, lease: ExecTurnLease) -> None:
        _ = self._leases.pop(lease.lease_id, None)
        lease.request_cancel()
        lease.mark_cancelled()
        cwd = lease.plan.canonical_cwd
        gate = self._cwd_locks.get(cwd) if cwd is not None else None
        if cwd is not None and gate is not None and gate.held == lease.lease_id:
            self._cwd_locks[cwd] = replace(self._cwd_locks[cwd], held=None)
            object.__setattr__(lease, "_cwd_lock_acquired", False)
            self._prune_gate(cwd)
        self._changed.notify_all()

    def _prune_gate(self, cwd: str) -> None:
        gate = self._cwd_locks.get(cwd)
        if gate is not None and not gate.held and not gate.waiters:
            del self._cwd_locks[cwd]

    def active_leases_snapshot(self) -> tuple[tuple[str, str, str], ...]:
        with self._lock:
            return tuple(
                (lease.lease_id, lease.plan.grant_id or "", lease.phase)
                for lease in self._leases.values()
            )

    def scoped_attach_allowed(self, lease_id: str, expected_scope: str) -> bool:
        with self._lock:
            lease = self._leases.get(lease_id)
            return (
                lease is not None
                and bool(expected_scope)
                and lease.plan.authorization_scope == expected_scope
                and not lease.revoked
                and not lease.cancelled
                and lease.phase in ("AUTHORIZED", "POSSIBLE_EFFECT")
            )
