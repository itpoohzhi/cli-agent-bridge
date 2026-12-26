"""W07 recovery under crashes and contention: durability order, process exit, flock.

The file doubles as its own child process: ``python <file> <role> <bundle path>``.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import sq_bundle_codec, sq_bundle_store
from core.sq_bundle_readback import FrameMatch, match_frame
from core.sq_bundle_receipt import (
    BundleIdentity, DurableReadback, RecoveryResult, RecoveryTicket, WriteReceipt, make_token,
)
from core.sq_bundle_store import CommitStatus, HealthBundleStore
from core.sq_file_lock import file_lock
from core.sq_types import ConfigSnapshot
from tests.test_sq_recovery_contract import (
    STUB_CODEC, Acknowledger, ProbeStore, make_state, unknown_commit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_HANG_GUARD_S = 20.0
_CONTENDED_LOCK_TIMEOUT_S = 0.05


@pytest.fixture(autouse=True)
def _stub_checkpoint_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, stub in STUB_CODEC:
        monkeypatch.setattr(sq_bundle_codec, name, stub)


def _child_crash(path: Path) -> None:
    class CrashingStore(HealthBundleStore):
        def _replace(self, source: Path, destination: Path) -> None:
            super()._replace(source, destination)
            _ = os.write(1, b"replaced\n")
            os._exit(0)

    _ = CrashingStore(path).save_atomic(make_state())
    raise SystemExit("crash seam was not reached")


def _child_hold(path: Path) -> None:
    """Hold the bundle flock, then publish a foreign successor on request."""
    staged = path.parent / "foreign" / path.name
    staged.parent.mkdir()
    foreign = make_state(boot_id="boot-foreign", epoch=6, seq=1)
    assert HealthBundleStore(staged).save_atomic(foreign) is CommitStatus.COMMITTED
    config = ConfigSnapshot()
    with file_lock(Path(f"{path}.lock"), file_lock_timeout_s=config.file_lock_timeout_s,
                   file_lock_poll_s=config.file_lock_poll_s):
        _ = os.write(1, b"locked\n")
        if sys.stdin.readline() == "replace\n":
            os.replace(staged, path)


def _spawn(role: str, path: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, __file__, role, str(path)], cwd=REPO_ROOT, text=True,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def test_recovery_syncs_directory_before_ack_and_never_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    events, ack, real_open = store.events, Acknowledger(ticket), os.open

    def spy_match(path: Path, expected: WriteReceipt, *, max_bytes: int, chunk_bytes: int) -> FrameMatch:
        events.append("match_frame")
        return match_frame(path, expected, max_bytes=max_bytes, chunk_bytes=chunk_bytes)

    def spy_open(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR) and str(path) != str(store.lock_path):
            events.append("write_open")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def spy_replace(*_paths: object) -> None:
        events.append("replace")

    def confirm(proof: DurableReadback) -> bool:
        events.append("confirm")
        store.seen.append(store.observed)
        return ack(proof)

    def snapshot() -> dict[str, tuple[int, int, bytes]]:
        return {
            item.name: (item.stat().st_ino, item.stat().st_mtime_ns, item.read_bytes())
            for item in tmp_path.iterdir() if item.suffix != ".lock"
        }

    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(sq_bundle_store, "match_frame", spy_match)
        patch.setattr(os, "open", spy_open)
        patch.setattr(os, "replace", spy_replace)
        patch.setattr(os, "rename", spy_replace)
        assert store.verify_unknown(ticket, confirm) is RecoveryResult.ACKED

    assert events == ["match_frame", "fsync_dir", "confirm"]
    assert store.seen == [previous, previous]  # not advanced at fsync nor at confirm
    assert store.observed == ticket.receipt.identity
    assert snapshot() == before


def test_directory_sync_failure_keeps_commit_unknown_retryable(tmp_path: Path) -> None:
    store, previous, ticket = unknown_commit(tmp_path / "bundle.json")
    ack = Acknowledger(ticket)
    store.fail_dir_sync = True
    assert store.verify_unknown(ticket, ack) is RecoveryResult.DIR_SYNC_FAILED
    assert ack.calls == [] and ack.pending is ticket
    assert store.observed == previous

    store.fail_dir_sync = False
    assert store.verify_unknown(ticket, ack) is RecoveryResult.ACKED
    assert store.observed == ticket.receipt.identity


def test_replaced_bundle_survives_exit_before_directory_sync(tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    with _spawn("crash", path) as child:
        out, err = child.communicate(timeout=_HANG_GUARD_S)
    assert (child.returncode, out) == (0, "replaced\n"), err
    assert list(tmp_path.glob(".bundle.json.*")) == []

    control = HealthBundleStore(tmp_path / "control.json")
    assert control.save_atomic(make_state()) is CommitStatus.COMMITTED
    payload = control.path.read_bytes()
    assert path.read_bytes() == payload

    expected = control.sealed(make_state())
    assert HealthBundleStore(path).load(0.0) == expected

    identity = BundleIdentity(
        expected.profile, expected.colour, expected.boot_id, expected.epoch,
        expected.seq, expected.fence_epoch, expected.seal,
    )
    receipt = WriteReceipt(identity, len(payload), hashlib.sha256(payload).digest())
    ticket = RecoveryTicket(make_token(), make_token(), receipt)
    recovered = ProbeStore(path)
    assert recovered.verify_unknown(ticket, Acknowledger(ticket)) is RecoveryResult.ACKED
    assert recovered.events == ["fsync_dir"] and recovered.observed == identity


def test_flock_holder_blocks_recovery_then_foreign_successor_wins(tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    store, previous, ticket = unknown_commit(path, file_lock_timeout_s=_CONTENDED_LOCK_TIMEOUT_S)
    ack = Acknowledger(ticket)
    with _spawn("hold", path) as child:
        assert child.stdout is not None
        ready = child.stdout.readline()
        assert ready == "locked\n", child.communicate(timeout=_HANG_GUARD_S)[1]
        assert store.verify_unknown(ticket, ack) is RecoveryResult.LOCK_TIMEOUT
        assert store.observed == previous and ack.calls == []
        _, err = child.communicate("replace\n", timeout=_HANG_GUARD_S)
        assert child.returncode == 0, err

    assert store.verify_unknown(ticket, ack) is RecoveryResult.MISMATCH
    assert store.observed == previous and ack.calls == [] and store.events == []
    foreign = make_state(boot_id="boot-foreign", epoch=6, seq=1)
    assert HealthBundleStore(path).load(0.0) == store.sealed(foreign)


def _child_main(role: str, path: Path) -> None:
    for name, stub in STUB_CODEC:
        setattr(sq_bundle_codec, name, stub)
    {"crash": _child_crash, "hold": _child_hold}[role](path)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        _child_main(sys.argv[1], Path(sys.argv[2]))
    else:
        raise SystemExit(pytest.main([__file__]))
