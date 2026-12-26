"""SQ worker reconcile: exact-k ACK under coalescing, dirty-age, and retry policy."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event

import pytest

from core.sq_bundle_receipt import (
    BundleIdentity,
    DurableReadback,
    RecoveryResult,
    RecoveryTicket,
    WriteReceipt,
)
from core.sq_bundle_store import BundleCommitError, CommitStatus
from core.sq_storage_recovery import RECOVERY_FLAG_ENV, RecoveryConfig
from core.sq_storage_worker import StorageWorker

_T0 = 100.0
_GUARD_S = 5.0  # hang guard only; ordering is enforced by Events
_FAIL_CLOSED_ENV = "BRIDGE_SQ_OLDEST_UNACKED_FAIL_CLOSED_S"
_CONFIG = RecoveryConfig(enabled=True, chunk_bytes=64, base_interval_s=1.0, max_backoff_s=60.0)
_DISABLED = RecoveryConfig(enabled=False, chunk_bytes=64, base_interval_s=1.0, max_backoff_s=60.0)


@dataclass(frozen=True, slots=True)
class _Gate:
    entered: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)

    def block(self) -> None:
        self.entered.set()
        assert self.release.wait(_GUARD_S)


def _open_gate() -> _Gate:
    gate = _Gate()
    gate.release.set()
    return gate


class _UnknownCommitError(BundleCommitError):
    def __init__(self, receipt: WriteReceipt | None) -> None:
        Exception.__init__(self, "commit unknown")
        self.status = CommitStatus.COMMIT_UNKNOWN
        self.receipt = receipt


class _Rig:
    def __init__(
        self, *, config: RecoveryConfig | None = _CONFIG, unknown_first: bool = True,
        bare_status: bool = False, with_receipt: bool = True,
    ) -> None:
        identity = BundleIdentity("local", "blue", "boot", 1, 7, 0, "seal")
        self.receipt = WriteReceipt(identity, 128, bytes(32)) if with_receipt else None
        self.unknown_first, self.bare_status = unknown_first, bare_status
        self.now = _T0
        self.result = RecoveryResult.ACKED
        self.saved: list[str] = []
        self.tickets: list[RecoveryTicket] = []
        self.write_gate, self.read_gate = _open_gate(), _open_gate()
        self.worker: StorageWorker[str] = StorageWorker(
            self._save, clock=lambda: self.now, verify_fn=self._verify, recovery_config=config,
        )

    def _save(self, payload: str) -> CommitStatus:
        self.saved.append(payload)
        self.write_gate.block()
        if not self.unknown_first or len(self.saved) > 1:
            return CommitStatus.COMMITTED
        if self.bare_status:
            return CommitStatus.COMMIT_UNKNOWN
        raise _UnknownCommitError(self.receipt)

    def _verify(
        self, ticket: RecoveryTicket, confirm: Callable[[DurableReadback], bool], chunk_bytes: int,
    ) -> RecoveryResult:
        self.tickets.append(ticket)
        self.read_gate.block()
        if self.result is not RecoveryResult.ACKED:
            return self.result
        return RecoveryResult.ACKED if confirm(DurableReadback(ticket)) else RecoveryResult.STALE

    def hold_unknown(self) -> None:
        self.worker.submit(7, "p7", now_s=_T0)
        assert not self.worker.flush_once(_T0)
        assert self.worker.commit_unknown


def _pending(worker: StorageWorker[str]) -> object:
    return getattr(worker, "_pending")


def test_barriered_write_read_ack_preserves_newer_pending() -> None:
    rig = _Rig()
    rig.write_gate, rig.read_gate = _Gate(), _Gate()
    rig.worker.submit(7, "p7", now_s=_T0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        write = pool.submit(rig.worker.flush_once, _T0)
        assert rig.write_gate.entered.wait(_GUARD_S)
        rig.worker.submit(8, "p8", now_s=_T0 + 0.1)
        rig.write_gate.release.set()
        assert write.result(_GUARD_S) is False
        rig.now = _T0 + 1.0
        read = pool.submit(rig.worker.reconcile_once, rig.now)
        assert rig.read_gate.entered.wait(_GUARD_S)
        rig.worker.submit(9, "p9", now_s=rig.now)
        assert rig.worker.commit_unknown and rig.worker.acked_seq == -1
        rig.read_gate.release.set()
        assert read.result(_GUARD_S) is RecoveryResult.ACKED
    assert rig.worker.acked_seq == 7 and not rig.worker.commit_unknown
    assert _pending(rig.worker) == (9, "p9")
    assert rig.worker.oldest_unacked_at_s == _T0
    assert rig.worker.recovery_metrics.attempts == 1
    assert rig.worker.recovery_metrics.acked == 1
    assert rig.worker.flush_once(rig.now)
    assert rig.saved == ["p7", "p9"] and rig.worker.acked_seq == 9
    assert rig.worker.oldest_unacked_at_s is None


@pytest.mark.parametrize(
    ("limit", "age", "closed"),
    [
        ("3.0", 2.999, False), ("3.0", 3.000, True), ("3.0", 3.001, True),
        ("1.25", 1.249, False), ("1.25", 1.250, True), ("1.25", 1.251, True),
    ],
)
def test_dirty_age_boundary_survives_exact_k_ack(
    monkeypatch: pytest.MonkeyPatch, limit: str, age: float, closed: bool,
) -> None:
    monkeypatch.setenv(_FAIL_CLOSED_ENV, limit)
    rig = _Rig()
    rig.hold_unknown()
    rig.worker.submit(9, "p9", now_s=_T0 + 0.5)
    rig.now = _T0 + 1.0
    assert rig.worker.reconcile_once(rig.now) is RecoveryResult.ACKED
    assert rig.worker.acked_seq == 7 and _pending(rig.worker) == (9, "p9")
    assert rig.worker.oldest_unacked_at_s == _T0
    assert rig.worker.is_fail_closed(_T0 + age) is closed


@pytest.mark.parametrize("bare_status", [False, True])
def test_generic_unknown_stays_fail_closed_without_reads(bare_status: bool) -> None:
    rig = _Rig(bare_status=bare_status, with_receipt=False)
    rig.hold_unknown()
    assert rig.worker.reconcile_once(_T0 + 1000.0) is None
    assert rig.tickets == [] and rig.worker.recovery_metrics.attempts == 0
    assert rig.worker.recovery_metrics.last_reason == "no_receipt"
    assert rig.worker.commit_unknown and rig.worker.is_fail_closed(_T0)
    assert not rig.worker.flush_once(_T0 + 1000.0)
    assert rig.saved == ["p7"] and _pending(rig.worker) == (7, "p7")


@pytest.mark.parametrize("stale_seq", [7, 6])
def test_duplicate_or_lower_seq_keeps_pending_and_age(stale_seq: int) -> None:
    rig = _Rig(unknown_first=False)
    rig.worker.submit(7, "p7", now_s=_T0)
    rig.worker.submit(stale_seq, "stale", now_s=_T0 + 2.0)
    assert _pending(rig.worker) == (7, "p7")
    assert rig.worker.oldest_unacked_at_s == _T0
    assert rig.worker.flush_once(_T0 + 2.0)
    rig.worker.submit(stale_seq, "stale", now_s=_T0 + 3.0)
    assert _pending(rig.worker) is None
    assert rig.worker.oldest_unacked_at_s is None


@pytest.mark.parametrize("seq", [7, 99])
def test_bare_mark_reconciled_is_noop_for_ticketed_unknown(seq: int) -> None:
    rig = _Rig()
    rig.hold_unknown()
    before = rig.worker.status
    rig.worker.mark_reconciled(seq)
    assert rig.worker.status == before
    assert rig.worker.commit_unknown and rig.worker.acked_seq == -1
    assert _pending(rig.worker) == (7, "p7")
    assert rig.worker.oldest_unacked_at_s == _T0


@pytest.mark.parametrize("config", [_DISABLED, None], ids=["explicit", "env_default"])
def test_disabled_recovery_never_reads_back(
    monkeypatch: pytest.MonkeyPatch, config: RecoveryConfig | None,
) -> None:
    monkeypatch.delenv(RECOVERY_FLAG_ENV, raising=False)
    rig = _Rig(config=config)
    rig.hold_unknown()
    assert rig.worker.reconcile_once(_T0 + 1000.0) is None
    assert rig.tickets == [] and rig.worker.recovery_metrics.attempts == 0
    assert rig.worker.commit_unknown and rig.worker.acked_seq == -1


@pytest.mark.parametrize(
    "outcome",
    [
        RecoveryResult.MISMATCH, RecoveryResult.CORRUPT,
        RecoveryResult.DIR_SYNC_FAILED, RecoveryResult.LOCK_TIMEOUT,
    ],
)
def test_non_acked_result_preserves_state_and_backs_off(outcome: RecoveryResult) -> None:
    rig = _Rig()
    rig.result = outcome
    rig.hold_unknown()
    rig.worker.submit(9, "p9", now_s=_T0 + 0.5)
    for attempt, due_s in enumerate((1.0, 3.0, 7.0), start=1):
        assert rig.worker.reconcile_once(_T0 + due_s - 0.001) is None
        rig.now = _T0 + due_s
        assert rig.worker.reconcile_once(rig.now) is outcome
        assert len(rig.tickets) == attempt
    assert len({id(ticket.attempt_token) for ticket in rig.tickets}) == 3
    assert rig.worker.commit_unknown and rig.worker.acked_seq == -1
    assert _pending(rig.worker) == (9, "p9")
    assert rig.worker.oldest_unacked_at_s == _T0
    assert rig.worker.recovery_metrics.failed == 3
    assert rig.worker.recovery_metrics.last_reason == outcome.name.lower()
    assert not rig.worker.flush_once(rig.now) and rig.saved == ["p7"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
