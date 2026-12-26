"""SQ queue FSM: coalesced pending work, published status and proof-gated recovery."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import TIMEOUT_MAX, Event, RLock, Thread
from typing import Generic, Literal, TypeVar

from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS
from core.sq_bundle_receipt import DurableReadback, OfferResult, RecoveryResult, RecoveryTicket, WriteReceipt, make_token, ticket_matches
from core.sq_bundle_store import BundleCommitError, CommitStatus
from core.sq_storage_recovery import RecoveryBackoffState, RecoveryConfig, initial_retry_deadline
from core.sq_storage_recovery import is_retry_due, load_recovery_config, next_retry_state, recovery_reason_code

_LOG = logging.getLogger("core.sq_storage_worker")  # historical name, kept for existing log filters
PayloadT = TypeVar("PayloadT")
_WRITE_FAILURE_THRESHOLD = 10

def _seconds(name: str) -> float:
    default = float(SQ_THRESHOLD_ENV_DEFAULTS[name])
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if 0 < value <= TIMEOUT_MAX else default

@dataclass(frozen=True, slots=True)
class StorageStatus:
    acked_seq: int
    oldest_unacked_at_s: float | None
    commit_unknown: bool
    consecutive_write_failures: int
    last_successful_flush_at_s: float | None

@dataclass(frozen=True, slots=True)
class RecoveryMetrics:
    attempts: int
    acked: int
    failed: int
    last_reason: str | None

@dataclass(frozen=True, slots=True)
class UnknownCommit:
    seq: int
    ticket: RecoveryTicket
    backoff: RecoveryBackoffState

class StorageQueue(Generic[PayloadT]):
    """State and transitions of one single-writer queue; StorageWorker adds the thread."""

    def __init__(
        self, save_fn: Callable[[PayloadT], CommitStatus | bool | None], *, clock: Callable[[], float] | None = None,
        verify_fn: Callable[[RecoveryTicket, Callable[[DurableReadback], bool], int], RecoveryResult] | None = None,
        recovery_config: RecoveryConfig | None = None, binding_token: object | None = None,
        is_owner_active: Callable[[], bool] | None = None, monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._save_fn, self._clock = save_fn, clock or time.time
        self._mono_clock = monotonic_clock if monotonic_clock is not None else (time.monotonic if clock is None else clock)
        self._shared_clock = monotonic_clock is None and clock is not None
        self._verify_fn, self._recovery_config, self._is_owner_active = verify_fn, recovery_config, is_owner_active
        self._binding_token = make_token() if binding_token is None else binding_token
        self.interval_s = _seconds("BRIDGE_SQ_WORKER_INTERVAL_S")
        self.fail_closed_after_s = _seconds("BRIDGE_SQ_OLDEST_UNACKED_FAIL_CLOSED_S")
        self._lock = RLock()
        self._wake, self._stopping, self._idle = Event(), Event(), Event()
        self._idle.set()
        self._thread: Thread | None = None
        self._pending: tuple[int, PayloadT] | None = None
        self._unknown_seq: int | None = None
        self._unknown: UnknownCommit | None = None
        self._mark_permit_ticket: RecoveryTicket | None = None
        self._phase: Literal["IDLE", "WRITING", "READING"] = "IDLE"
        self._revoked, self._acked_seq, self._consecutive_write_failures = False, -1, 0
        self._oldest_unacked_at_s: float | None = None
        self._last_successful_flush_at_s: float | None = None
        self._status = StorageStatus(-1, None, False, 0, None)
        self._metrics = RecoveryMetrics(0, 0, 0, None)

    @property
    def status(self) -> StorageStatus:
        return self._status
    @property
    def acked_seq(self) -> int:
        return self._status.acked_seq
    @property
    def oldest_unacked_at_s(self) -> float | None:
        return self._status.oldest_unacked_at_s
    @property
    def commit_unknown(self) -> bool:
        return self._status.commit_unknown
    @property
    def recovery_metrics(self) -> RecoveryMetrics:
        return self._metrics
    @property
    def is_revoked(self) -> bool:
        return self._revoked
    @property
    def binding_token(self) -> object:
        return self._binding_token
    @property
    def owner_active_guard(self) -> Callable[[], bool] | None:
        return self._is_owner_active

    def is_fail_closed(self, now_s: float) -> bool:
        status = self._status
        oldest = status.oldest_unacked_at_s
        return status.commit_unknown or (oldest is not None and now_s - oldest >= self.fail_closed_after_s)

    def submit(self, seq: int, payload: PayloadT, *, now_s: float | None = None) -> None:
        """Replace older pending work without advancing the first unacked timestamp."""
        submitted_at = self._clock() if now_s is None else now_s
        with self._lock:
            if not self._revoked:
                self._enqueue(seq, payload, submitted_at)

    def try_submit(self, seq: int, payload: PayloadT, *, now_s: float) -> OfferResult:
        """Like submit(), but report BUSY instead of waiting and REJECTED once fenced."""
        if not self._lock.acquire(blocking=False):
            return OfferResult.BUSY
        try:
            if self._revoked or self._stopping.is_set():
                return OfferResult.REJECTED
            self._enqueue(seq, payload, now_s)
            return OfferResult.ACCEPTED
        finally:
            self._lock.release()

    def _enqueue(self, seq: int, payload: PayloadT, submitted_at: float) -> None:
        if seq <= self._acked_seq or (self._pending is not None and seq <= self._pending[0]):
            return
        self._pending = (seq, payload)
        if self._oldest_unacked_at_s is None:
            self._oldest_unacked_at_s = submitted_at
        self._publish()
        self._wake.set()

    def _publish(self) -> None:
        self._status = StorageStatus(self._acked_seq, self._oldest_unacked_at_s, self._unknown_seq is not None,
                                     self._consecutive_write_failures, self._last_successful_flush_at_s)

    def _ack(self, seq: int, now_s: float) -> None:
        self._acked_seq = max(self._acked_seq, seq)
        if self._pending is not None and self._pending[0] <= self._acked_seq:
            self._pending = None
            self._oldest_unacked_at_s = None
        self._consecutive_write_failures = 0
        self._last_successful_flush_at_s = now_s

    def mark_reconciled(self, seq: int) -> None:
        """Acknowledge verified read-back covering the uncertain write; tickets need a permit."""
        now_s = self._clock()
        with self._lock:
            unknown = self._unknown
            if self._revoked or self._unknown_seq is None or seq < self._unknown_seq:
                return
            if unknown is not None and (self._mark_permit_ticket is not unknown.ticket or seq != unknown.seq):
                return
            self._mark_permit_ticket = self._unknown = self._unknown_seq = None
            self._ack(seq, now_s)
            self._publish()
            self._wake.set()

    def _accept_readback(self, proof: DurableReadback) -> bool:
        """Acknowledge a proof without waiting; any contention or mismatch fails closed."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            unknown = self._unknown
            if (unknown is None or self._revoked or self._stopping.is_set() or self._phase != "READING"
                    or (self._is_owner_active is not None and not self._is_owner_active())
                    or not ticket_matches(unknown.ticket, proof.ticket) or proof.ticket.receipt.identity.seq != unknown.seq):
                return False
            self._mark_permit_ticket = unknown.ticket
            try:
                self.mark_reconciled(unknown.seq)
            finally:
                self._mark_permit_ticket = None
            return self._unknown is None
        finally:
            self._lock.release()

    def revoke_binding(self) -> None:
        with self._lock:
            self._revoked = True
            self._wake.set()

    def try_retire_if_clean(self) -> bool:
        with self._lock:
            if self._revoked or self._pending is not None or self._unknown_seq is not None or not self._idle.is_set():
                return False
            self.revoke_binding()
            return True

    def try_reserve_io(self) -> bool:
        """Claim the single I/O slot for detached work; pair every True with release_io()."""
        with self._lock:
            if self._revoked or self._stopping.is_set() or not self._idle.is_set():
                return False
            self._idle.clear()
            self._phase = "WRITING"
            return True

    def release_io(self) -> None:
        with self._lock:
            self._phase = "IDLE"
            self._idle.set()

    def _policy(self) -> RecoveryConfig:  # reloaded per use unless injected: restartless kill-switch
        return self._recovery_config or load_recovery_config(default_base_interval_s=self.interval_s)

    def _save(self, payload: PayloadT) -> tuple[CommitStatus, WriteReceipt | None]:
        try:
            result = self._save_fn(payload)
        except BundleCommitError as exc:
            return exc.status, exc.receipt
        except Exception:
            return CommitStatus.ABORTED_BEFORE_REPLACE, None
        if isinstance(result, CommitStatus):
            return result, None
        return (CommitStatus.ABORTED_BEFORE_REPLACE if result is False else CommitStatus.COMMITTED), None

    def _mono_at(self, now_s: float) -> float:
        # Backoff time. A lone injected `clock` doubles as the monotonic one, so the caller's reading of it is used.
        return now_s if self._shared_clock else self._mono_clock()

    def _hold_unknown(self, seq: int, receipt: WriteReceipt | None, now_s: float) -> None:
        self._unknown_seq, self._unknown = seq, None
        if receipt is None:  # generic unknown: nothing to prove, so never read back
            self._metrics = replace(self._metrics, last_reason=recovery_reason_code("no_receipt"))
            return
        ticket = RecoveryTicket(self._binding_token, make_token(), receipt)
        self._unknown = UnknownCommit(seq, ticket, initial_retry_deadline(self._mono_at(now_s), self._policy()))

    def flush_once(self, now_s: float, *, background: bool = False) -> bool:
        """Try at most one write. A concurrent writer or unknown commit defers the step."""
        with self._lock:
            if (background and (self._stopping.is_set() or self._revoked)) or self._unknown_seq is not None:
                return False
            if self._pending is None or not self._idle.is_set():
                return self._pending is None
            seq, payload = self._pending
            self._idle.clear()
            self._phase = "WRITING"
        try:
            result, receipt = self._save(payload)
            with self._lock:
                if result is CommitStatus.COMMITTED:
                    self._ack(seq, now_s)
                else:
                    if result is CommitStatus.COMMIT_UNKNOWN:
                        self._hold_unknown(seq, receipt, now_s)
                    self._consecutive_write_failures += 1
                failures = self._consecutive_write_failures
                self._publish()
            if failures == _WRITE_FAILURE_THRESHOLD:
                _LOG.warning("sq_storage_write_failed seq=%d failures=%d", seq, failures)
            return result is CommitStatus.COMMITTED
        finally:
            self.release_io()

    def reconcile_once(self, now_s: float, *, mono_now_s: float | None = None) -> RecoveryResult | None:
        """Run at most one due read-back; None means that no attempt was made."""
        verify = self._verify_fn
        mono_s = self._mono_at(now_s) if mono_now_s is None else mono_now_s
        with self._lock:
            unknown, policy = self._unknown, self._policy()
            if (verify is None or unknown is None or not policy.enabled or self._revoked or self._stopping.is_set()
                    or not self._idle.is_set() or not is_retry_due(unknown.backoff, mono_s)):
                return None
            self._idle.clear()
            self._phase = "READING"
            self._metrics = replace(self._metrics, attempts=self._metrics.attempts + 1)
        try:
            try:
                result = verify(unknown.ticket, self._accept_readback, policy.chunk_bytes)
            except Exception as exc:
                _LOG.warning("sq_storage_recovery_error seq=%d error=%s", unknown.seq, type(exc).__name__)
                result = RecoveryResult.IO_ERROR
            with self._lock:
                return self._settle(unknown.ticket, result, mono_s, policy)
        finally:
            self.release_io()

    def _settle(self, tried: RecoveryTicket, result: RecoveryResult, mono_s: float, policy: RecoveryConfig) -> RecoveryResult:
        current = self._unknown
        if current is None:  # only this attempt's permit can clear a ticketed unknown
            self._metrics = replace(self._metrics, acked=self._metrics.acked + 1, last_reason=recovery_reason_code(RecoveryResult.ACKED))
            return RecoveryResult.ACKED
        outcome = RecoveryResult.STALE if result is RecoveryResult.ACKED else result
        self._metrics = replace(self._metrics, failed=self._metrics.failed + 1, last_reason=recovery_reason_code(outcome))
        if not self._revoked and current.ticket.attempt_token is tried.attempt_token:
            ticket = replace(current.ticket, attempt_token=make_token())  # a late proof of this attempt is stale
            self._unknown = UnknownCommit(current.seq, ticket, next_retry_state(current.backoff, mono_s, policy))
        return outcome
