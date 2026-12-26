from __future__ import annotations
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from threading import Event, Thread
import pytest
from core.sq_bundle_receipt import BundleIdentity, DurableReadback, OfferResult, RecoveryResult, RecoveryTicket, WriteReceipt, make_token
from core.sq_bundle_store import BundleCommitError, CommitStatus
from core.sq_storage_recovery import RecoveryConfig
from core.sq_storage_worker import StorageWorker
_T0 = 100.0
_GUARD_S = 5.0  # hang guard only; ordering is enforced by Events
_CONFIG = RecoveryConfig(enabled=True, chunk_bytes=64, base_interval_s=1.0, max_backoff_s=60.0)
_Confirm = Callable[[DurableReadback], bool]
_Probe = Callable[[RecoveryTicket, _Confirm], RecoveryResult]

@dataclass(frozen=True, slots=True)
class _Gate:
    entered: Event = field(default_factory=Event)
    release: Event = field(default_factory=Event)
    def block(self) -> None:
        self.entered.set()
        assert self.release.wait(_GUARD_S)
class _UnknownCommitError(BundleCommitError):
    def __init__(self, receipt: WriteReceipt) -> None:
        Exception.__init__(self, "commit unknown")
        self.status = CommitStatus.COMMIT_UNKNOWN
        self.receipt = receipt
def _honest(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
    return RecoveryResult.ACKED if confirm(DurableReadback(ticket)) else RecoveryResult.STALE
def _with_seq(ticket: RecoveryTicket, seq: int) -> RecoveryTicket:
    identity = replace(ticket.receipt.identity, seq=seq)
    return replace(ticket, receipt=replace(ticket.receipt, identity=identity))

class _Rig:
    def __init__(self, *, binding_token: object | None = None, receipt_seq: int = 7, unknown_first: bool = True) -> None:
        identity = BundleIdentity("local", "blue", "boot", 1, receipt_seq, 0, "seal")
        self.receipt = WriteReceipt(identity, 128, bytes(32))
        self.unknown_first = unknown_first
        self.now = _T0
        self.owner_active = True
        self.saved: list[str] = []
        self.write_gate = _Gate()
        self.write_gate.release.set()
        self.probe: _Probe = _honest
        self.worker: StorageWorker[str] = StorageWorker(
            self._save, clock=lambda: self.now, verify_fn=self._verify, recovery_config=_CONFIG,
            binding_token=binding_token, is_owner_active=lambda: self.owner_active)
    def _save(self, payload: str) -> CommitStatus:
        self.saved.append(payload)
        self.write_gate.block()
        if self.unknown_first and len(self.saved) == 1:
            raise _UnknownCommitError(self.receipt)
        return CommitStatus.COMMITTED
    def _verify(self, ticket: RecoveryTicket, confirm: _Confirm, chunk_bytes: int) -> RecoveryResult:
        return self.probe(ticket, confirm)
    def hold_unknown(self) -> None:
        self.worker.submit(7, "p7", now_s=_T0)
        assert not self.worker.flush_once(_T0)
        self.now = _T0 + 1.0
    def reconcile(self) -> RecoveryResult | None:
        return self.worker.reconcile_once(self.now)
    def assert_still_unknown(self) -> None:
        assert self.worker.commit_unknown and self.worker.acked_seq == -1
        assert _pending(self.worker) == (7, "p7")
        assert self.worker.oldest_unacked_at_s == _T0
def _pending(worker: StorageWorker[str]) -> object:
    return getattr(worker, "_pending")
def _thread(worker: StorageWorker[str]) -> Thread:
    thread = getattr(worker, "_thread")
    assert isinstance(thread, Thread)
    return thread

@pytest.mark.parametrize("stale_field", ["binding_token", "attempt_token"])
def test_stale_token_is_rejected(stale_field: str) -> None:
    rig, verdicts = _Rig(), list[bool]()
    rig.hold_unknown()
    def probe(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        forged = replace(ticket, binding_token=make_token()) if stale_field == "binding_token" else replace(ticket, attempt_token=make_token())
        verdicts.append(confirm(DurableReadback(forged)))
        return RecoveryResult.ACKED
    rig.probe = probe
    assert rig.reconcile() is RecoveryResult.STALE
    assert verdicts == [False]
    rig.assert_still_unknown()

def test_late_proof_from_previous_attempt_is_rejected() -> None:
    rig, verdicts = _Rig(), list[bool]()
    attempts: list[tuple[RecoveryTicket, _Confirm]] = []
    rig.hold_unknown()
    def first(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        attempts.append((ticket, confirm))
        return RecoveryResult.MISMATCH
    rig.probe = first
    assert rig.reconcile() is RecoveryResult.MISMATCH
    old_ticket, old_confirm = attempts[0]
    assert old_confirm(DurableReadback(old_ticket)) is False
    def second(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        verdicts.append(confirm(DurableReadback(old_ticket)))
        verdicts.append(confirm(DurableReadback(ticket)))
        return RecoveryResult.ACKED
    rig.probe, rig.now = second, _T0 + 3.0
    assert rig.reconcile() is RecoveryResult.ACKED
    assert verdicts == [False, True] and rig.worker.acked_seq == 7

@pytest.mark.parametrize("shared_binding", [False, True])
def test_aba_identical_receipt_with_distinct_tokens_is_rejected(shared_binding: bool) -> None:
    binding = make_token()
    old = _Rig(binding_token=binding)
    new = _Rig(binding_token=binding if shared_binding else make_token())
    tickets: list[RecoveryTicket] = []
    verdicts: list[bool] = []
    def capture(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        tickets.append(ticket)
        return RecoveryResult.MISSING
    def replay(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        tickets.append(ticket)
        verdicts.append(confirm(DurableReadback(tickets[0])))
        return RecoveryResult.ACKED
    old.probe, new.probe = capture, replay
    old.hold_unknown()
    new.hold_unknown()
    assert old.reconcile() is RecoveryResult.MISSING
    assert new.reconcile() is RecoveryResult.STALE
    assert tickets[0].receipt == tickets[1].receipt
    assert tickets[0].attempt_token is not tickets[1].attempt_token
    assert (tickets[0].binding_token is tickets[1].binding_token) is shared_binding
    assert verdicts == [False]
    new.assert_still_unknown()

@pytest.mark.parametrize("forged", [True, False])
def test_wrong_seq_readback_is_rejected(forged: bool) -> None:
    rig, verdicts = _Rig(receipt_seq=7 if forged else 8), list[bool]()
    rig.hold_unknown()
    def probe(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        verdicts.append(confirm(DurableReadback(_with_seq(ticket, 8) if forged else ticket)))
        return RecoveryResult.ACKED
    rig.probe = probe
    assert rig.reconcile() is RecoveryResult.STALE
    assert verdicts == [False]
    rig.assert_still_unknown()

@pytest.mark.parametrize("fence", ["revoke", "stop"])
def test_fence_racing_after_readback_blocks_ack(fence: str) -> None:
    rig, gate, verdicts = _Rig(), _Gate(), list[bool]()
    rig.hold_unknown()
    def probe(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        proof = DurableReadback(ticket)
        gate.block()
        verdicts.append(confirm(proof))
        return RecoveryResult.ACKED
    rig.probe = probe
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(rig.reconcile)
        assert gate.entered.wait(_GUARD_S)
        if fence == "revoke":
            rig.worker.revoke_binding()
        else:
            assert rig.worker.stop(0.0) is False
        gate.release.set()
        assert attempt.result(_GUARD_S) is RecoveryResult.STALE
    assert verdicts == [False]
    rig.assert_still_unknown()

def test_inactive_owner_blocks_ack() -> None:
    rig = _Rig()
    rig.hold_unknown()
    rig.owner_active = False
    assert rig.reconcile() is RecoveryResult.STALE
    rig.assert_still_unknown()
    rig.owner_active, rig.now = True, _T0 + 3.0
    assert rig.reconcile() is RecoveryResult.ACKED
    assert rig.worker.acked_seq == 7

def test_stop_timeout_during_readback_keeps_single_writer() -> None:
    rig, gate, verdicts = _Rig(), _Gate(), list[bool]()
    rig.hold_unknown()
    def probe(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        gate.block()
        verdicts.append(confirm(DurableReadback(ticket)))
        return RecoveryResult.ACKED
    rig.probe = probe
    rig.worker.start()
    try:
        assert gate.entered.wait(_GUARD_S)
        thread = _thread(rig.worker)
        assert rig.worker.stop(0.0) is False and thread.is_alive()
        rig.worker.start()
        assert _thread(rig.worker) is thread
        assert not rig.worker.flush_once(rig.now)
        assert not rig.worker.try_retire_if_clean()
    finally:
        gate.release.set()
    assert rig.worker.stop(_GUARD_S) and not thread.is_alive()
    assert verdicts == [False] and rig.saved == ["p7"]
    rig.assert_still_unknown()

def test_stop_timeout_during_write_keeps_single_writer() -> None:
    rig = _Rig(unknown_first=False)
    rig.write_gate = _Gate()
    rig.worker.submit(7, "p7", now_s=_T0)
    rig.worker.start()
    try:
        assert rig.write_gate.entered.wait(_GUARD_S)
        thread = _thread(rig.worker)
        assert rig.worker.stop(0.0) is False and thread.is_alive()
        rig.worker.submit(8, "p8", now_s=_T0 + 0.5)
        rig.worker.start()
        assert _thread(rig.worker) is thread
        assert not rig.worker.flush_once(_T0 + 0.5)
        assert rig.saved == ["p7"]
    finally:
        rig.write_gate.release.set()
    assert rig.worker.stop(_GUARD_S) and not thread.is_alive()
    assert rig.worker.acked_seq == 7 and rig.saved == ["p7"]
    assert _pending(rig.worker) == (8, "p8") and rig.worker.oldest_unacked_at_s == _T0

@pytest.mark.parametrize("dirt", ["pending", "unknown"])
def test_try_retire_refuses_dirty_worker(dirt: str) -> None:
    rig = _Rig()
    if dirt == "pending":
        rig.worker.submit(7, "p7", now_s=_T0)
    else:
        rig.hold_unknown()
    assert not rig.worker.try_retire_if_clean()
    assert not rig.worker.is_revoked

def test_try_retire_refuses_busy_io_then_retires_clean() -> None:
    rig, gate = _Rig(), _Gate()
    rig.hold_unknown()
    def probe(ticket: RecoveryTicket, confirm: _Confirm) -> RecoveryResult:
        result = _honest(ticket, confirm)
        gate.block()
        return result
    rig.probe = probe
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempt = pool.submit(rig.reconcile)
        try:
            assert gate.entered.wait(_GUARD_S)
            assert not rig.worker.commit_unknown and _pending(rig.worker) is None
            assert not rig.worker.try_retire_if_clean()
        finally:
            gate.release.set()
        assert attempt.result(_GUARD_S) is RecoveryResult.ACKED
    assert rig.worker.try_retire_if_clean() and rig.worker.is_revoked
    assert rig.worker.try_submit(8, "p8", now_s=_T0 + 2.0) is OfferResult.REJECTED
    assert not rig.worker.try_retire_if_clean()

@pytest.mark.parametrize("fence", ["revoke", "stop"])
def test_try_submit_busy_then_rejected_after_fence(fence: str) -> None:
    rig = _Rig()
    with ThreadPoolExecutor(max_workers=1) as pool, getattr(rig.worker, "_lock"):
        offer = pool.submit(rig.worker.try_submit, 7, "p7", now_s=_T0)
        assert offer.result(_GUARD_S) is OfferResult.BUSY
    assert _pending(rig.worker) is None
    assert rig.worker.try_submit(7, "p7", now_s=_T0) is OfferResult.ACCEPTED
    if fence == "revoke":
        rig.worker.revoke_binding()
    else:
        assert rig.worker.stop(0.0)
    assert rig.worker.try_submit(8, "p8", now_s=_T0 + 1.0) is OfferResult.REJECTED
    assert _pending(rig.worker) == (7, "p7")

if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
