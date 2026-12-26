"""Atomic single-file store for the SQ checkpoint and its mirror projection.

One ``os.replace`` publishes both halves, so a reader never pairs a new checkpoint
with an old mirror. A failure before it keeps the old file; a failure after it
leaves the outcome unknown until the caller reads the bundle back.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast

from core.sq_checkpoint_codec import CheckpointCorruptError, CheckpointEnvelope, encode_checkpoint, validate_envelope
from core.sq_file_lock import file_lock, open_regular
from core.sq_mirror_fsm import RESERVED_KEYS, CacheLockError, Records, is_owned_record, record_expiry, record_stamp
from core.sq_policy import validate_policy_config
from core.sq_types import ConfigSnapshot

BUNDLE_SCHEMA_VERSION = 2
# The policy default doubles as the ceiling: settings may only shorten the wait.
_LOCK_TIMEOUT_CEILING_S = ConfigSnapshot().file_lock_timeout_s
# CacheLockError is an OSError, but the mirror validators raise it for bad content.
_CONTENT_ERRORS = (CacheLockError, ValueError, TypeError, OverflowError, RecursionError)


@dataclass(frozen=True, slots=True)
class BundleState:
    """One generation of SQ health; ``seal`` identifies the persisted payload.

    The store always recomputes ``seal``, so a stale value never reaches the disk.
    """

    profile: str
    colour: str
    epoch: int
    boot_id: str
    seq: int
    checkpoint: CheckpointEnvelope
    mirror_entries: Records
    mirror_tombstones: Records
    fence_epoch: int
    seal: str = ""


class CommitStatus(Enum):
    """What the caller may assume about the file after a save."""

    COMMITTED = "committed"
    ABORTED_BEFORE_REPLACE = "aborted_before_replace"
    COMMIT_UNKNOWN = "commit_unknown"


class BundleCommitError(OSError):
    """A save that was not confirmed; ``status`` tells whether the file changed."""

    def __init__(self, message: str, *, status: CommitStatus, path: Path) -> None:
        super().__init__(f"{message} [{status.value}]: {path}")
        self.status: CommitStatus = status
        self.path: Path = path


_FIELDS = frozenset((*BundleState.__dataclass_fields__, "schema_version"))


def _require_successor(candidate: BundleState, known: BundleState | None) -> None:
    """Refuse a state that cannot follow a known one; an exact retry is allowed."""
    if known is None:
        return
    if (candidate.profile, candidate.colour) != (known.profile, known.colour):
        raise CheckpointCorruptError("Bundle belongs to another profile or colour")
    if candidate.fence_epoch < known.fence_epoch or candidate.epoch < known.epoch:
        raise CheckpointCorruptError("Bundle epoch or fence regressed")
    if candidate.epoch > known.epoch:
        return
    if candidate.boot_id != known.boot_id:
        raise CheckpointCorruptError("Bundle epoch is owned by another boot")
    if candidate.seq < known.seq or (candidate.seq == known.seq and candidate.seal != known.seal):
        raise CheckpointCorruptError("Bundle sequence did not advance")


def _lock_timeout(value: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("SQ bundle lock timeout must be finite and positive")
    return min(float(value), _LOCK_TIMEOUT_CEILING_S)


def _canonical(body: dict[str, object]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(body: dict[str, object]) -> str:
    return hashlib.sha256(_canonical(body)).hexdigest()


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise CheckpointCorruptError("Duplicate JSON key")
    return result


def _text(body: dict[str, object], name: str) -> str:
    value = body[name]
    if not isinstance(value, str) or not value.strip():
        raise CheckpointCorruptError(f"Bundle {name} must be a non-empty string")
    return value


def _count(body: dict[str, object], name: str) -> int:
    value = body[name]
    if type(value) is not int or value < 0:
        raise CheckpointCorruptError(f"Bundle {name} must be a non-negative integer")
    return value


def _mirror_records(body: dict[str, object], name: str, epoch: int) -> Records:
    """Validate mirror entries or tombstones against the bundle epoch."""
    value = body[name]
    if not isinstance(value, dict):
        raise CheckpointCorruptError(f"Bundle {name} must be an object")
    records = cast(Records, value)
    for key, record in records.items():
        if not key.strip() or key in RESERVED_KEYS or not isinstance(record, dict):
            raise CheckpointCorruptError(f"Invalid record in bundle {name}")
        stamp = record_stamp(record)
        if name == "mirror_tombstones":
            valid = stamp is not None and "expires_at" not in record
        else:
            valid = record_expiry(record) >= 0 and isinstance(record.get("reason"), str)
        if not valid or (stamp is not None and stamp[1] > epoch):
            raise CheckpointCorruptError(f"Malformed or too new record in bundle {name}")
    return records


def _parse_state(body: dict[str, object], seal: str, config: ConfigSnapshot, now_s: float | None) -> BundleState:
    """Build a state whose parts agree on their epoch and owner."""
    epoch, boot_id, fence_epoch = _count(body, "epoch"), _text(body, "boot_id"), _count(body, "fence_epoch")
    checkpoint = validate_envelope(body["checkpoint"], config, now_s)
    if fence_epoch > epoch or checkpoint.epoch > epoch:
        raise CheckpointCorruptError("Bundle part is newer than its bundle")
    if checkpoint.epoch == epoch and checkpoint.boot_id != boot_id:
        raise CheckpointCorruptError("Checkpoint and bundle owners differ")
    entries = _mirror_records(body, "mirror_entries", epoch)
    tombstones = _mirror_records(body, "mirror_tombstones", epoch)
    if any(key in tombstones and is_owned_record(record) for key, record in entries.items()):
        raise CheckpointCorruptError("Mirror key is both active and removed")
    return BundleState(_text(body, "profile"), _text(body, "colour"), epoch, boot_id,
                       _count(body, "seq"), checkpoint, entries, tombstones, fence_epoch, seal)


def _decode(payload: bytes, config: ConfigSnapshot, now_s: float | None) -> BundleState:
    """Verify size, keys, schema and seal before trusting any value."""
    try:
        if len(payload) > config.checkpoint_max_bytes:
            raise CheckpointCorruptError("Bundle byte capacity exceeded")
        raw: object = json.loads(payload, object_pairs_hook=_unique_object)
        if not isinstance(raw, dict) or raw.keys() != _FIELDS:
            raise CheckpointCorruptError("Invalid bundle fields")
        body = cast("dict[str, object]", raw)
        seal = body.pop("seal")
        if not isinstance(seal, str) or seal != _digest(body):
            raise CheckpointCorruptError("Bundle seal mismatch")
        if _count(body, "schema_version") != BUNDLE_SCHEMA_VERSION:
            raise CheckpointCorruptError("Unknown bundle schema")
        return _parse_state(body, seal, config, now_s)
    except _CONTENT_ERRORS as error:
        raise CheckpointCorruptError(f"Invalid bundle: {error}") from error


def _encode(state: BundleState, config: ConfigSnapshot) -> tuple[BundleState, bytes]:
    """Seal a state and prove that the reader accepts the bytes before publishing."""
    body: dict[str, object] = {name: getattr(state, name) for name in _FIELDS - {"seal", "schema_version"}}
    body["schema_version"] = BUNDLE_SCHEMA_VERSION
    body["checkpoint"] = json.loads(encode_checkpoint(state.checkpoint, config))
    payload = _canonical({**body, "seal": _digest(body)})
    return _decode(payload, config, None), payload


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
        self._observed: BundleState | None = None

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
                    _require_successor(state, self._observed)
                    self._observed = state
                return state
        except FileNotFoundError:
            return None

    def save_atomic(self, state: BundleState, *, file_lock_timeout_s: float | None = None) -> CommitStatus:
        """Publish checkpoint and mirror with one replace and two fsyncs.

        Returns COMMITTED or raises BundleCommitError. After COMMIT_UNKNOWN the
        caller must read the bundle back; saving the same state again is allowed.
        """
        failure_status = CommitStatus.ABORTED_BEFORE_REPLACE
        try:
            candidate, payload = _encode(state, self._config)
            timeout_s = self.file_lock_timeout_s if file_lock_timeout_s is None else file_lock_timeout_s
            with self._locked(_lock_timeout(timeout_s)):
                _require_successor(candidate, self._read(None))
                _require_successor(candidate, self._observed)
                self._stage_and_replace(payload)
                failure_status = CommitStatus.COMMIT_UNKNOWN
                self._fsync_dir(self.path.parent)
                self._observed = candidate
        except (OSError, *_CONTENT_ERRORS) as error:
            raise BundleCommitError("SQ bundle save not confirmed", status=failure_status, path=self.path) from error
        return CommitStatus.COMMITTED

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
