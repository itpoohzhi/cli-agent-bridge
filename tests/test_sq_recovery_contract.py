"""W07 recovery contract: only the exact, un-superseded frame may be acknowledged.

The checkpoint codec is replaced by a two-field typed stub: these tests cover the
bundle frame, seal, successor guard and acknowledgement, not checkpoint content.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import cast

import pytest

from core import sq_bundle_codec
from core.sq_bundle_receipt import (
    BundleIdentity, DurableReadback, RecoveryResult, RecoveryTicket, make_token, ticket_matches,
)
from core.sq_bundle_store import BundleCommitError, BundleState, CommitStatus, HealthBundleStore
from core.sq_checkpoint_codec import CheckpointEnvelope
from core.sq_types import ConfigSnapshot


@dataclass(frozen=True, slots=True)
class StubEnvelope:
    epoch: int
    boot_id: str


def _envelope(epoch: int, boot_id: str) -> CheckpointEnvelope:
    return cast(CheckpointEnvelope, cast(object, StubEnvelope(epoch, boot_id)))


def _stub_encode(envelope: CheckpointEnvelope, _config: ConfigSnapshot) -> bytes:
    return json.dumps({"boot_id": envelope.boot_id, "epoch": envelope.epoch}).encode()


def _stub_validate(raw: object, _config: ConfigSnapshot, _now_s: float | None) -> CheckpointEnvelope:
    body = cast("dict[str, object]", raw)
    return _envelope(cast(int, body["epoch"]), cast(str, body["boot_id"]))


STUB_CODEC: tuple[tuple[str, object], ...] = (
    ("encode_checkpoint", _stub_encode), ("validate_envelope", _stub_validate),
)


def make_state(
    *, profile: str = "profile-a", colour: str = "blue", boot_id: str = "boot-a",
    epoch: int = 5, seq: int = 7, fence_epoch: int = 2,
) -> BundleState:
    return BundleState(profile, colour, epoch, boot_id, seq, _envelope(epoch, boot_id), {}, {}, fence_epoch)


class ProbeStore(HealthBundleStore):
    """Real store with a failable, observable directory sync."""

    def __init__(self, path: Path, *, file_lock_timeout_s: float | None = None) -> None:
        super().__init__(path, file_lock_timeout_s=file_lock_timeout_s)
        self.fail_dir_sync: bool = False
        self.events: list[str] = []
        self.seen: list[object] = []

    @property
    def observed(self) -> BundleState | BundleIdentity | None:
        return self._observed

    def _fsync_dir(self, directory: Path) -> None:
        self.events.append("fsync_dir")
        self.seen.append(self._observed)
        if self.fail_dir_sync:
            raise OSError("injected directory sync failure")
        super()._fsync_dir(directory)


@dataclass
class Acknowledger:
    """One-shot owner of a pending ticket, standing in for the worker."""

    pending: RecoveryTicket | None
    calls: list[DurableReadback] = field(default_factory=list)
    accepted: int = 0

    def __call__(self, proof: DurableReadback) -> bool:
        self.calls.append(proof)
        if self.pending is None or not ticket_matches(self.pending, proof.ticket):
            return False
        self.pending = None
        self.accepted += 1
        return True


def unknown_commit(
    path: Path, *, file_lock_timeout_s: float | None = None,
) -> tuple[ProbeStore, BundleState, RecoveryTicket]:
    """Commit seq 6, then leave seq 7 replaced but not directory-synced."""
    store = ProbeStore(path, file_lock_timeout_s=file_lock_timeout_s)
    previous = make_state(seq=6)
    assert store.save_atomic(previous) is CommitStatus.COMMITTED
    store.fail_dir_sync = True
    with pytest.raises(BundleCommitError) as caught:
        _ = store.save_atomic(make_state())
    store.fail_dir_sync = False
    receipt = caught.value.receipt
    assert caught.value.status is CommitStatus.COMMIT_UNKNOWN and receipt is not None
    store.events.clear()
    store.seen.clear()
    return store, store.sealed(previous), RecoveryTicket(make_token(), make_token(), receipt)


def _encoded_bytes(directory: Path, state: BundleState) -> bytes:
    directory.mkdir()
    store = HealthBundleStore(directory / "bundle.json")
    assert store.save_atomic(state) is CommitStatus.COMMITTED
    return store.path.read_bytes()


def _assert_rejected(
    store: ProbeStore, ticket: RecoveryTicket, previous: BundleState, expected: RecoveryResult,
) -> None:
    ack = Acknowledger(ticket)
    assert store.verify_unknown(ticket, ack) is expected
    assert ack.calls == [] and store.events == []
    assert store.observed == previous


# Every mutant keeps the frame length, so only the content can give it away.
_FIELD_MUTANTS: dict[str, BundleState] = {
    "profile": make_state(profile="profile-b"),
    "colour": make_state(colour="teal"),
    "boot_id": make_state(boot_id="boot-b"),
    "epoch": make_state(epoch=6),
    "seq": make_state(seq=8),
    "fence_epoch": make_state(fence_epoch=3),
    "seal": make_state(),  # the store recomputes seals, so this one is edited in bytes
}

_BYTE_MUTANTS: dict[str, tuple[Callable[[bytes], bytes], RecoveryResult]] = {
    "truncation": (lambda data: data[:-1], RecoveryResult.INCOMPLETE),
    "trailing_byte": (lambda data: data + b"\n", RecoveryResult.MISMATCH),
    "byte_flip": (lambda data: data[:9] + bytes((data[9] ^ 1,)) + data[10:], RecoveryResult.MISMATCH),
    "duplicate_key": (lambda data: b'{"seq":7,' + data[1:], RecoveryResult.MISMATCH),
}


@pytest.fixture(autouse=True)
def _stub_checkpoint_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, stub in STUB_CODEC:
        monkeypatch.setattr(sq_bundle_codec, name, stub)


@pytest.mark.parametrize("name", [item.name for item in fields(BundleIdentity)])
def test_identity_field_mutation_is_never_acknowledged(tmp_path: Path, name: str) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    data = _encoded_bytes(tmp_path / "other", _FIELD_MUTANTS[name])
    if name == "seal":
        seal = ticket.receipt.identity.seal
        flipped = ("1" if seal[0] == "0" else "0") + seal[1:]
        data = data.replace(seal.encode(), flipped.encode())
    assert data != store.path.read_bytes()
    _ = store.path.write_bytes(data)
    _assert_rejected(store, ticket, previous, RecoveryResult.MISMATCH)


@pytest.mark.parametrize("name", list(_BYTE_MUTANTS))
def test_damaged_frame_is_never_acknowledged(tmp_path: Path, name: str) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    mutate, expected = _BYTE_MUTANTS[name]
    _ = store.path.write_bytes(mutate(store.path.read_bytes()))
    _assert_rejected(store, ticket, previous, expected)


def test_foreign_newer_epoch_successor_is_a_mismatch(tmp_path: Path) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    foreign = make_state(boot_id="boot-foreign", epoch=6, seq=1)
    assert HealthBundleStore(store.path).save_atomic(foreign) is CommitStatus.COMMITTED
    assert HealthBundleStore(store.path).load(0.0) == store.sealed(foreign)
    _assert_rejected(store, ticket, previous, RecoveryResult.MISMATCH)


def test_exact_match_acks_once_and_stale_ticket_never_advances(tmp_path: Path) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    ack = Acknowledger(ticket)
    old_attempt = RecoveryTicket(ticket.binding_token, make_token(), ticket.receipt)
    assert store.verify_unknown(old_attempt, ack) is RecoveryResult.STALE
    assert store.observed == previous and ack.accepted == 0
    ack.calls.clear()

    assert store.verify_unknown(ticket, ack) is RecoveryResult.ACKED
    assert len(ack.calls) == 1 and ack.calls[0].ticket is ticket
    assert store.observed == ticket.receipt.identity

    assert store.verify_unknown(ticket, ack) is RecoveryResult.STALE
    assert store.observed == ticket.receipt.identity and ack.accepted == 1


def test_commit_unknown_remains_storage_unavailable_for_http(tmp_path: Path) -> None:
    from core.sq_http_boundary import is_commit_unknown, is_sq_boundary_error, should_skip_route_cb

    store = ProbeStore(tmp_path / "bundle.json")
    store.fail_dir_sync = True
    with pytest.raises(BundleCommitError) as caught:
        _ = store.save_atomic(make_state())
    assert caught.value.status is CommitStatus.COMMIT_UNKNOWN
    assert caught.value.receipt is not None
    assert is_sq_boundary_error(caught.value)
    assert is_commit_unknown(caught.value)
    assert should_skip_route_cb(caught.value)
    unrelated = ValueError("unrelated")
    assert not is_sq_boundary_error(unrelated)
    assert not is_commit_unknown(unrelated)
    assert not should_skip_route_cb(unrelated)
