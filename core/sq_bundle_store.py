"""Atomic single-file store for the SQ checkpoint and its mirror projection.

One ``os.replace`` publishes both halves, so a reader never pairs a new checkpoint
with an old mirror. A failure before it keeps the old file; a failure after it
leaves the outcome unknown until the caller reads the bundle back.
"""

from __future__ import annotations

import math
import os
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile

from core.sq_bundle_codec import (
    _CONTENT_ERRORS, _FIELDS, BUNDLE_SCHEMA_VERSION, BundleState, _decode, _encode,
    _identity_of, _lock_timeout, _receipt_of, _require_successor,
)
from core.sq_bundle_readback import FrameMatchKind, match_frame
from core.sq_bundle_receipt import BundleIdentity, DurableReadback, RecoveryResult, RecoveryTicket, WriteReceipt
from core.sq_checkpoint_codec import CheckpointCorruptError
from core.sq_file_lock import file_lock, open_regular
from core.sq_policy import validate_policy_config
from core.sq_types import ConfigSnapshot

__all__ = [
    "BUNDLE_SCHEMA_VERSION", "BundleCommitError", "BundleState", "CommitStatus", "HealthBundleStore",
    "_FIELDS", "_decode", "_encode", "_lock_timeout", "_require_successor",
]

_FRAME_FAILURES = {
    FrameMatchKind.MISSING: RecoveryResult.MISSING,
    FrameMatchKind.INCOMPLETE: RecoveryResult.INCOMPLETE,
    FrameMatchKind.MISMATCH: RecoveryResult.MISMATCH,
    FrameMatchKind.CORRUPT: RecoveryResult.CORRUPT,
    FrameMatchKind.IO_ERROR: RecoveryResult.IO_ERROR,
}


class CommitStatus(Enum):
    """What the caller may assume about the file after a save."""

    COMMITTED = "committed"
    ABORTED_BEFORE_REPLACE = "aborted_before_replace"
    COMMIT_UNKNOWN = "commit_unknown"


class BundleCommitError(OSError):
    """An unconfirmed save; ``receipt`` describes the frame of a COMMIT_UNKNOWN."""

    def __init__(
        self, message: str, *, status: CommitStatus, path: Path, receipt: WriteReceipt | None = None,
    ) -> None:
        super().__init__(f"{message} [{status.value}]: {path}")
        self.status: CommitStatus = status
        self.path: Path = path
        self.receipt: WriteReceipt | None = receipt


class HealthBundleStore:
    """Serialize bundle access with a bounded flock beside the bundle file."""

    def __init__(
        self, path: str | Path, *, config: ConfigSnapshot | None = None,
        file_lock_timeout_s: float | None = None,
    ) -> None:
        """Bind a path; an explicit lock timeout overrides the policy snapshot."""
        self.path: Path = Path(path)
        self.lock_path: Path = Path(f"{self.path}.lock")
        self._config: ConfigSnapshot = validate_policy_config(asdict(config) if config is not None else None)
        timeout_s = self._config.file_lock_timeout_s if file_lock_timeout_s is None else file_lock_timeout_s
        self.file_lock_timeout_s: float = _lock_timeout(timeout_s)
        # Recovery proves bytes without decoding them, so it leaves only an identity here.
        self._observed: BundleState | BundleIdentity | None = None

    @property
    def _observed_identity(self) -> BundleIdentity | None:
        known = self._observed
        return _identity_of(known) if isinstance(known, BundleState) else known

    def sealed(self, state: BundleState) -> BundleState:
        """Return the state as it would be persisted, for a later read-back comparison."""
        return _encode(state, self._config)[0]

    def load(self, now_s: float) -> BundleState | None:
        """Return the verified bundle, or None if absent.

        Lock timeouts and I/O failures stay OSError: they do not prove corruption.
        ``seal`` describes the stored bytes; checkpoint windows are pruned at now_s.
        """
        if not math.isfinite(now_s) or now_s < 0:
            raise ValueError("now_s must be finite and non-negative")
        try:
            with self._locked(self.file_lock_timeout_s):
                state = self._read(now_s)
                if state is not None:
                    _require_successor(state, self._observed_identity)
                    self._observed = state
                return state
        except FileNotFoundError:
            return None

    def save_atomic(self, state: BundleState, *, file_lock_timeout_s: float | None = None) -> CommitStatus:
        """Publish checkpoint and mirror with one replace and two fsyncs.

        Returns COMMITTED or raises BundleCommitError. After COMMIT_UNKNOWN the
        caller must read the bundle back; saving the same state again is allowed.
        """
        replaced: tuple[BundleState, bytes] | None = None
        try:
            candidate, payload = _encode(state, self._config)
            timeout_s = self.file_lock_timeout_s if file_lock_timeout_s is None else file_lock_timeout_s
            with self._locked(_lock_timeout(timeout_s)):
                _require_successor(candidate, self._read(None))
                _require_successor(candidate, self._observed_identity)
                self._stage_and_replace(payload)
                replaced = candidate, payload
                self._fsync_dir(self.path.parent)
                self._observed = candidate
        except (OSError, *_CONTENT_ERRORS) as error:
            status = CommitStatus.ABORTED_BEFORE_REPLACE if replaced is None else CommitStatus.COMMIT_UNKNOWN
            receipt = None if replaced is None else _receipt_of(*replaced)
            raise BundleCommitError("SQ bundle save not confirmed", status=status,
                                    path=self.path, receipt=receipt) from error
        return CommitStatus.COMMITTED

    def verify_unknown(
        self, ticket: RecoveryTicket, confirm: Callable[[DurableReadback], bool], *, chunk_bytes: int = 65536,
    ) -> RecoveryResult:
        """Prove that an unknown commit is durable and acknowledge it under one flock.

        ``confirm`` runs with the flock held, so it must not call back into the store.
        """
        locked, result = False, RecoveryResult.IO_ERROR
        try:
            with self._locked(self.file_lock_timeout_s):
                locked = True
                result = self._verify_locked(ticket, confirm, chunk_bytes)
        except OSError as error:
            if not locked and isinstance(error, TimeoutError):
                return RecoveryResult.LOCK_TIMEOUT
        # A failed unlock must not hide an acknowledgement that already happened.
        return result

    def _verify_locked(
        self, ticket: RecoveryTicket, confirm: Callable[[DurableReadback], bool], chunk_bytes: int,
    ) -> RecoveryResult:
        identity = ticket.receipt.identity
        frame = match_frame(self.path, ticket.receipt, max_bytes=self._config.checkpoint_max_bytes,
                            chunk_bytes=chunk_bytes)
        if frame.kind is not FrameMatchKind.MATCH:
            return _FRAME_FAILURES[frame.kind]
        try:
            _require_successor(identity, self._observed_identity)
        except CheckpointCorruptError:
            return RecoveryResult.MISMATCH
        try:
            self._fsync_dir(self.path.parent)
        except OSError:
            return RecoveryResult.DIR_SYNC_FAILED
        if not confirm(DurableReadback(ticket)):
            return RecoveryResult.STALE
        self._observed = identity
        return RecoveryResult.ACKED

    def _locked(self, timeout_s: float) -> AbstractContextManager[None]:
        return file_lock(self.lock_path, file_lock_timeout_s=timeout_s,
                         file_lock_poll_s=self._config.file_lock_poll_s)

    def _check_target(self) -> None:
        """Reject symlinks and other non-regular targets without following them."""
        try:
            mode = self.path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise CheckpointCorruptError("Bundle path is not a regular file")

    def _read(self, now_s: float | None) -> BundleState | None:
        self._check_target()
        try:
            descriptor = open_regular(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as source:
            payload = source.read(self._config.checkpoint_max_bytes + 1)
        return _decode(payload, self._config, now_s)

    def _stage_and_replace(self, payload: bytes) -> None:
        """Sync a private temporary file, then swap it in; remove it on failure."""
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="wb", dir=self.path.parent,
                                    prefix=f".{self.path.name}.", delete=False) as target:
                temporary = Path(target.name)
                os.fchmod(target.fileno(), 0o600)
                _ = target.write(payload)
                target.flush()
                self._fsync_file(target.fileno())
            self._check_target()
            self._replace(temporary, self.path)
        except BaseException:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise

    # Fault-injection seams: tests subclass the store instead of patching os.
    def _fsync_file(self, descriptor: int) -> None:
        os.fsync(descriptor)

    def _replace(self, source: Path, destination: Path) -> None:
        os.replace(source, destination)

    def _fsync_dir(self, directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
