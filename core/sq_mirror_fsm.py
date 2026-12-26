"""Pure ownership, expiry and generation transitions for the SQ mirror."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from core.sq_cache_projection import CacheProjectionDelta

Record = dict[str, object]
Records = dict[str, Record]
Stamp = tuple[str, int, int]
_STAMP_FIELDS = ("mirror_boot_id", "mirror_epoch", "mirror_version")
_SQ_REASONS = ("sliding_quarantine", "quarantine_v2")
TOMBSTONES_KEY = "_tombstones"
FENCE_KEY = "_sq_fence"
OVERLAYS_KEY = "_sq_overlays"
RESERVED_KEYS = frozenset((TOMBSTONES_KEY, FENCE_KEY, OVERLAYS_KEY))


class CacheLockError(OSError):
    """Refuse an invalid or unsafe cache transaction."""


@dataclass(frozen=True, slots=True)
class CacheApplyResult:
    """Accepted and rejected deltas, and expired SQ projections pruned."""

    applied: int
    rejected: int
    pruned: int


class Ownership(Enum):
    EMPTY = "empty"
    UNOWNED_ACTIVE = "unowned_active"
    UNOWNED_EXPIRED = "unowned_expired"
    OWNED_ACTIVE = "owned_active"
    OWNED_EXPIRED = "owned_expired"
    TOMBSTONE = "tombstone"


class _Event(Enum):
    PRUNE = "prune"
    SET = "set"
    CLEAR = "clear"


_PRUNED_STATE = {
    Ownership.EMPTY: Ownership.EMPTY,
    Ownership.UNOWNED_ACTIVE: Ownership.UNOWNED_ACTIVE,
    Ownership.UNOWNED_EXPIRED: Ownership.EMPTY,
    Ownership.OWNED_ACTIVE: Ownership.OWNED_ACTIVE,
    Ownership.OWNED_EXPIRED: Ownership.TOMBSTONE,
    Ownership.TOMBSTONE: Ownership.TOMBSTONE,
}
# Valid SET and CLEAR events advance SQ ownership independently of a quota.
_TRANSITIONS = {
    state: {
        _Event.PRUNE: pruned,
        _Event.SET: Ownership.OWNED_ACTIVE,
        _Event.CLEAR: Ownership.TOMBSTONE,
    }
    for state, pruned in _PRUNED_STATE.items()
}


@dataclass(frozen=True, slots=True)
class MirrorRow:
    """The SQ projection or tombstone, alongside an independent legacy quota."""

    owned: Record | None = None
    unowned: Record | None = None
    tombstone: Record | None = None


@dataclass(frozen=True, slots=True)
class MirrorSnapshot:
    owned: Records
    unowned: Records
    tombstones: Records
    fence_epoch: int | None = None


def record_stamp(record: Mapping[str, object]) -> Stamp | None:
    """Validate a full stamp and accept the historical standalone mirror_version."""
    if "mirror_boot_id" not in record and "mirror_epoch" not in record:
        return None
    boot, epoch, version = (record.get(field) for field in _STAMP_FIELDS)
    if not isinstance(boot, str) or not boot.strip():
        raise CacheLockError("Некорректный mirror_boot_id")
    if type(epoch) is not int or type(version) is not int:
        raise CacheLockError("Некорректное поколение")
    if epoch < 0 or version < 0:
        raise CacheLockError("Отрицательное поколение")
    return boot, epoch, version


def stamp_record(stamp: Stamp) -> Record:
    return dict(zip(_STAMP_FIELDS, stamp))


def is_owned_record(record: Mapping[str, object]) -> bool:
    """Recognize stamped SQ entries and migrated quarantine projections."""
    return record_stamp(record) is not None or record.get("reason") in _SQ_REASONS


def record_expiry(record: Record) -> float:
    value = record.get("expires_at")
    if type(value) not in (int, float):
        raise CacheLockError("Некорректный expires_at")
    result = float(cast("int | float", value))
    if not math.isfinite(result) or result < 0:
        raise CacheLockError("Некорректный expires_at")
    return result


def classify_record(record: Record | None, now_s: float) -> Ownership:
    """Classify a validated entry or tombstone at the supplied time."""
    if record is None:
        return Ownership.EMPTY
    if "expires_at" not in record:
        return Ownership.TOMBSTONE
    active = record_expiry(record) > now_s
    if is_owned_record(record):
        return Ownership.OWNED_ACTIVE if active else Ownership.OWNED_EXPIRED
    return Ownership.UNOWNED_ACTIVE if active else Ownership.UNOWNED_EXPIRED


def delta_allowed(delta: CacheProjectionDelta, previous: Stamp | None, fence_epoch: int | None) -> bool:
    """Reject compacted epochs and compare the retained generation for this key."""
    if fence_epoch is not None and delta.epoch <= fence_epoch:
        return False
    if previous is None:
        return True
    boot, epoch, version = previous
    if delta.epoch != epoch:
        return delta.epoch > epoch
    if delta.boot_id != boot:
        return False
    return delta.pair_version > version or (
        delta.action == "clear" and delta.pair_version == version
    )


def apply_mirror_delta(
    row: MirrorRow, delta: CacheProjectionDelta, now_s: float, fence_epoch: int | None
) -> MirrorRow | None:
    """Return a replacement row, or None when the stamp is inadmissible."""
    if delta.cache_key in RESERVED_KEYS:
        raise CacheLockError("Зарезервированный ключ")
    if not isinstance(delta.reason, str):
        raise CacheLockError("Некорректный reason")
    previous = row.owned or row.tombstone
    stamp = record_stamp(previous) if previous is not None else None
    if not delta_allowed(delta, stamp, fence_epoch):
        return None
    state = classify_record(previous or row.unowned, now_s)
    event = _Event.SET if delta.action == "set" and delta.expires_at_s > now_s else _Event.CLEAR
    quota = row.unowned if classify_record(row.unowned, now_s) is Ownership.UNOWNED_ACTIVE else None
    record = stamp_record((delta.boot_id, delta.epoch, delta.pair_version))
    if _TRANSITIONS[state][event] is Ownership.TOMBSTONE:
        return MirrorRow(unowned=quota, tombstone=record)
    record.update(expires_at=delta.expires_at_s, reason=delta.reason)
    return MirrorRow(owned=record, unowned=quota)


def _compact_tombstones(
    snapshot: MirrorSnapshot, incoming_epoch: int
) -> tuple[Records, int | None]:
    live_stamps = (record_stamp(record) for record in snapshot.owned.values())
    cutoff = min((stamp[1] for stamp in live_stamps if stamp is not None), default=incoming_epoch)
    cutoff = min(cutoff, incoming_epoch)
    retained: Records = {}
    fence = snapshot.fence_epoch
    for key, record in snapshot.tombstones.items():
        stamp = record_stamp(record)
        if stamp is None:
            raise CacheLockError("Tombstone без поколения")
        if stamp[1] < cutoff:
            fence = stamp[1] if fence is None else max(fence, stamp[1])
        else:
            retained[key] = record
    return retained, fence


def prune_and_compact(
    snapshot: MirrorSnapshot, now_s: float, *, incoming_epoch: int | None = None
) -> MirrorSnapshot:
    """Prune expired values and optionally compact tombstones older than live epochs."""
    owned: Records = {}
    unowned = {
        key: record for key, record in snapshot.unowned.items()
        if _TRANSITIONS[classify_record(record, now_s)][_Event.PRUNE] is Ownership.UNOWNED_ACTIVE
    }
    tombstones = dict(snapshot.tombstones)
    for key, record in snapshot.owned.items():
        if _TRANSITIONS[classify_record(record, now_s)][_Event.PRUNE] is Ownership.OWNED_ACTIVE:
            owned[key] = record
        elif (stamp := record_stamp(record)) is not None:
            tombstones[key] = stamp_record(stamp)
    pruned = MirrorSnapshot(owned, unowned, tombstones, snapshot.fence_epoch)
    if incoming_epoch is None:
        return pruned
    tombstones, fence = _compact_tombstones(pruned, incoming_epoch)
    return MirrorSnapshot(owned, unowned, tombstones, fence)


def apply_mirror_batch(
    snapshot: MirrorSnapshot, deltas: tuple[CacheProjectionDelta, ...], now_s: float, max_keys: int
) -> tuple[MirrorSnapshot, CacheApplyResult]:
    """Apply a batch to private copies, leaving its input untouched on failure."""
    state = prune_and_compact(snapshot, now_s)
    pruned = len(snapshot.owned) - len(state.owned)
    applied = 0
    for delta in deltas:
        key = delta.cache_key
        row = MirrorRow(state.owned.get(key), state.unowned.get(key), state.tombstones.get(key))
        replacement = apply_mirror_delta(row, delta, now_s, state.fence_epoch)
        if replacement is None:
            continue
        new_key = row.owned is None and row.tombstone is None
        if new_key and len(state.owned) + len(state.tombstones) >= max_keys:
            state = prune_and_compact(state, now_s, incoming_epoch=delta.epoch)
            if len(state.owned) + len(state.tombstones) >= max_keys:
                raise CacheLockError("Превышен max_keys; защита не вытесняется")
        for records, record in (
            (state.owned, replacement.owned),
            (state.unowned, replacement.unowned),
            (state.tombstones, replacement.tombstone),
        ):
            if record is None:
                records.pop(key, None)
            else:
                records[key] = record
        applied += 1
    return state, CacheApplyResult(applied, len(deltas) - applied, pruned)


def active_records(snapshot: MirrorSnapshot, now_s: float) -> Records:
    """Expose the SQ projection and retain the legacy view for equal deadlines."""
    active = {key: record for key, record in snapshot.unowned.items() if record_expiry(record) > now_s}
    for key, record in snapshot.owned.items():
        expires_at = record_expiry(record)
        quota = active.get(key)
        if expires_at > now_s and (quota is None or record_expiry(quota) != expires_at):
            active[key] = record
    return active


def generation_high_water_mark(snapshot: MirrorSnapshot) -> int:
    high = snapshot.fence_epoch or 0
    for records in (snapshot.owned, snapshot.tombstones):
        for record in records.values():
            stamp = record_stamp(record)
            if stamp is not None:
                high = max(high, stamp[1])
    return high
