"""Реестр очистки PGID с проверкой владения по (lease_id, epoch, pid, start_identity) (GRAFT-04)."""

# pyright: strict

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
import signal
import threading
import time
from typing import Final

DEFAULT_TERMINATE_GRACE_S: Final[float] = 1.0


@dataclass(frozen=True, slots=True)
class PgidEntry:
    """Паспорт владения группой процессов одной активной аренды."""

    lease_id: str
    epoch: int
    pid: int
    pgid: int
    start_identity: str


@dataclass(frozen=True, slots=True)
class PgidCleanupResult:
    """Итог попытки завершения группы процессов без чужих сигналов."""

    terminated: bool
    foreign_skipped: bool
    sigterm_sent: bool
    sigkill_sent: bool
    reaped: bool


SignalFn = Callable[[int, int], None]
IdentityFn = Callable[[int], str | None]
AliveFn = Callable[[int], bool]
ReapFn = Callable[[int], None]


def _default_killpg(pgid: int, sig: int) -> None:
    os.killpg(pgid, sig)


def _default_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _default_reap(pid: int) -> None:
    try:
        _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


@dataclass(frozen=True, slots=True)
class PgidHooks:
    """Хуки завершения и проверки владения для тестируемой очистки PGID."""

    killpg_fn: SignalFn = _default_killpg
    identity_fn: IdentityFn | None = None
    alive_fn: AliveFn = _default_alive
    reap_fn: ReapFn = _default_reap
    grace_s: float = DEFAULT_TERMINATE_GRACE_S
    on_foreign: Callable[[], None] | None = None


class PgidCleanupRegistry:
    """Гарантирует завершение только собственных PGID: SIGTERM -> grace -> SIGKILL -> waitpid."""

    def __init__(self, hooks: PgidHooks | None = None) -> None:
        cfg = hooks or PgidHooks()
        self._lock: threading.Lock = threading.Lock()
        self._entries: dict[tuple[str, int], PgidEntry] = {}
        self._killpg: SignalFn = cfg.killpg_fn
        self._identity: IdentityFn | None = cfg.identity_fn
        self._alive: AliveFn = cfg.alive_fn
        self._reap: ReapFn = cfg.reap_fn
        self._grace_s: float = max(0.0, cfg.grace_s)
        self._on_foreign: Callable[[], None] | None = cfg.on_foreign

    def register(self, entry: PgidEntry) -> None:
        """Регистрирует группу процессов под ключом (lease_id, epoch)."""
        if not entry.lease_id or entry.epoch < 1 or entry.pid <= 0 or entry.pgid <= 0 or not entry.start_identity:
            raise ValueError("invalid_pgid_entry")
        with self._lock:
            self._entries[(entry.lease_id, entry.epoch)] = entry

    def unregister(self, lease_id: str, epoch: int) -> PgidEntry | None:
        with self._lock:
            return self._entries.pop((lease_id, epoch), None)

    def active_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()

    def terminate_owned(
        self,
        lease_id: str,
        epoch: int,
        *,
        expected_start_identity: str | None = None,
    ) -> PgidCleanupResult:
        """Останавливает группу только если совпали lease_id, epoch и start_identity."""
        entry = self.unregister(lease_id, epoch)
        if entry is None:
            return PgidCleanupResult(False, False, False, False, False)
        if expected_start_identity is not None and entry.start_identity != expected_start_identity:
            if self._on_foreign is not None:
                self._on_foreign()
            return PgidCleanupResult(False, True, False, False, False)
        if self._identity is not None and self._identity(entry.pid) != entry.start_identity:
            if self._on_foreign is not None:
                self._on_foreign()
            return PgidCleanupResult(False, True, False, False, False)
        sigterm_sent = False
        sigkill_sent = False
        try:
            self._killpg(entry.pgid, signal.SIGTERM)
            sigterm_sent = True
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + self._grace_s
        while self._alive(entry.pid) and time.monotonic() < deadline:
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        if self._alive(entry.pid):
            try:
                self._killpg(entry.pgid, signal.SIGKILL)
                sigkill_sent = True
            except (ProcessLookupError, PermissionError):
                pass
        self._reap(entry.pid)
        return PgidCleanupResult(True, False, sigterm_sent, sigkill_sent, True)
