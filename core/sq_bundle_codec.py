"""Pure v2 codec of the SQ bundle: canonical JSON, seal, validation, successor guard.

No file I/O happens here; ``core.sq_bundle_store`` owns the file and its lock.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import cast

from core.sq_bundle_receipt import BundleIdentity, WriteReceipt
from core.sq_checkpoint_codec import CheckpointCorruptError, CheckpointEnvelope, encode_checkpoint, validate_envelope
from core.sq_mirror_fsm import RESERVED_KEYS, CacheLockError, Records, is_owned_record, record_expiry, record_stamp
from core.sq_types import ConfigSnapshot

__all__ = [
    "BUNDLE_SCHEMA_VERSION", "BundleState", "_CONTENT_ERRORS", "_FIELDS", "_decode", "_encode",
    "_identity_of", "_lock_timeout", "_receipt_of", "_require_successor",
]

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


_FIELDS = frozenset((*BundleState.__dataclass_fields__, "schema_version"))


def _identity_of(state: BundleState) -> BundleIdentity:
    return BundleIdentity(state.profile, state.colour, state.boot_id, state.epoch,
                          state.seq, state.fence_epoch, state.seal)


def _receipt_of(state: BundleState, payload: bytes) -> WriteReceipt:
    """Describe already encoded bytes without encoding them again."""
    return WriteReceipt(_identity_of(state), len(payload), hashlib.sha256(payload).digest())


def _require_successor(candidate: BundleState | BundleIdentity, known: BundleState | BundleIdentity | None) -> None:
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
