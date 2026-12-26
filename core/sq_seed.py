# pyright: strict
"""Seed an offline generation from a stable, lock-free read of the active files."""
from __future__ import annotations

import json
import math
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS
from core.shared_state_lease import atomic_replace_bytes
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope, HealthCheckpointStore
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_file_lock import file_lock
from core.sq_mirror_fsm import (
    MirrorSnapshot, Records, generation_high_water_mark, record_expiry, record_stamp,
)
from core.sq_types import ConfigSnapshot, HealthState, PairKey

_BUDGET = "BRIDGE_SQ_CUTOVER_BUDGET_S"
DEFAULT_BUDGET_S = float(SQ_THRESHOLD_ENV_DEFAULTS[_BUDGET])


@dataclass(frozen=True, slots=True)
class SeedReceipt:
    donor_path: Path
    target_cooldowns_path: Path
    target_health_path: Path
    epoch: int
    boot_id: str
    seal: str
    imported_cooldowns: int
    imported_entries: int
    imported_tombstones: int


@dataclass(frozen=True, slots=True)
class CutoverBudget:
    deadline: float

    @classmethod
    def start(cls, budget_s: float = DEFAULT_BUDGET_S) -> CutoverBudget:
        if budget_s == DEFAULT_BUDGET_S:
            budget_s = float(os.environ.get(_BUDGET, budget_s))
        if type(budget_s) not in (int, float) or not math.isfinite(budget_s) or budget_s <= 0:
            raise ValueError("Invalid SQ cutover budget")
        return cls(time.monotonic() + budget_s)

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("SQ cutover budget exhausted")
        return seconds


def bundle_identity(path: Path) -> tuple[str, str]:
    """Match BundleWriter's generation layout, including standalone local stores."""
    directory = path.parent
    if directory.name == "admission":
        return directory.parent.parent.name, directory.parent.name
    return "local", "local"


def validate_seed_paths(sources: tuple[Path, ...], targets: tuple[Path, ...]) -> None:
    """Check lock inodes too: opening a lock may chmod it before taking flock."""
    paths = (*sources, *targets, *(Path(f"{p}.lock") for p in (*sources, *targets)))
    if len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("Overlapping SQ storage or lock paths")
    for path in (*targets, *(Path(f"{p}.lock") for p in targets)):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe SQ destination: {path}")


class _SnapshotReader(LockedCacheMirror):
    def snapshot(self) -> MirrorSnapshot:
        """Use the V1 codec without entering the mirror's write-capable lock."""
        before = self.cache_path.stat()
        snapshot, _ = self._read()
        if not os.path.samestat(before, self.cache_path.stat()):
            raise ValueError("SQ cache changed during read")
        return snapshot


class _BundleReader(HealthBundleStore):
    def snapshot(self, now_s: float) -> BundleState:
        """A V2 active generation may also donate without creating a lock."""
        state = self._read(now_s)
        if state is None or (state.profile, state.colour) != bundle_identity(self.path):
            raise ValueError("Missing or foreign SQ donor bundle")
        return state


def read_cooldowns(path: Path) -> Records:
    snapshot = _SnapshotReader(path).snapshot()
    if snapshot.owned or snapshot.tombstones or snapshot.fence_epoch is not None:
        raise ValueError("Unexpected SQ state in cooldowns")
    return snapshot.unowned


def _signature(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_donor(
    cache: Path, checkpoint: Path, now: float, config: ConfigSnapshot,
) -> tuple[MirrorSnapshot, CheckpointEnvelope | None, int]:
    before = _signature(cache), _signature(checkpoint)
    if checkpoint.name.endswith(".v2.json"):
        state = _BundleReader(checkpoint, config=config).snapshot(now)
        mirror = MirrorSnapshot(state.mirror_entries, read_cooldowns(cache),
                                state.mirror_tombstones, state.fence_epoch)
        saved, high = state.checkpoint, state.epoch
    else:
        mirror = _SnapshotReader(cache).snapshot()
        saved = HealthCheckpointStore(checkpoint, config=config, use_flock=False).load(now)
        high = generation_high_water_mark(mirror)
    if before != (_signature(cache), _signature(checkpoint)):
        raise ValueError("SQ donor changed during snapshot")
    return mirror, saved, max(high, saved.epoch if saved else 0)


def _checkpoint(mirror: MirrorSnapshot, epoch: int, now: float, boot: str) -> CheckpointEnvelope:
    """The runtime restores admission from checkpoint records, even for mirror-only V1."""
    entries: list[CheckpointEntry] = []
    for key, record in mirror.owned.items():
        model, sep, transport = key.rpartition("@")
        until = record_expiry(record)
        if not sep or until <= now:
            continue
        stamp = record_stamp(record)
        entries.append(CheckpointEntry(
            PairKey(model, transport), HealthState.QUARANTINED, 0, until, 0.0, epoch,
            stamp[2] if stamp else 0, quarantine_started_at_s=now,
        ))
    return CheckpointEnvelope(boot, epoch, now, tuple(entries))


def _owner(mirror: MirrorSnapshot, saved: CheckpointEnvelope | None, high: int) -> str:
    if saved is not None and saved.epoch == high:
        return saved.boot_id
    for records in (mirror.owned, mirror.tombstones):
        for record in records.values():
            stamp = record_stamp(record)
            if stamp is not None and stamp[1] == high:
                return stamp[0]
    return str(uuid4())


@dataclass(frozen=True, slots=True)
class _Seed:
    state: BundleState
    quotas: Records
    now: float
    budget: CutoverBudget
    config: ConfigSnapshot

    def publish(self, cooldowns: Path, health: Path) -> BundleState:
        for directory in {cooldowns.parent, health.parent}:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        timeout = min(self.config.file_lock_timeout_s, self.budget.remaining())
        with file_lock(Path(f"{cooldowns}.lock"), file_lock_timeout_s=timeout,
                       file_lock_poll_s=self.config.file_lock_poll_s):
            store = _SeedStore(health, cooldowns, self)
            expected = store.sealed(self.state)
            _ = store.save_atomic(expected, file_lock_timeout_s=self.budget.remaining())
            store.file_lock_timeout_s = min(store.file_lock_timeout_s, self.budget.remaining())
            restored = store.load(self.now)
            if restored is None or restored != expected:
                raise ValueError("SQ bundle read-back mismatch")
            if read_cooldowns(cooldowns) != self.quotas:
                raise ValueError("Cooldown read-back mismatch")
            _ = self.budget.remaining()
            return restored

    def payload(self, path: Path) -> bytes:
        # Never shorten a live cooldown already present on a retry.
        if path.exists():
            for key, record in read_cooldowns(path).items():
                previous = self.quotas.get(key)
                if record_expiry(record) > max(self.now, record_expiry(previous) if previous else 0):
                    self.quotas[key] = record
        return json.dumps(self.quotas, sort_keys=True, allow_nan=False).encode()


class _SeedStore(HealthBundleStore):
    """Publish quotas only after the store has checked the successor under its lock."""

    def __init__(self, path: Path, cooldowns: Path, seed: _Seed) -> None:
        super().__init__(path, config=seed.config, file_lock_timeout_s=seed.budget.remaining())
        self.cooldowns = cooldowns
        self.seed = seed

    def _replace(self, source: Path, destination: Path) -> None:
        # Both candidate locks are held. The health file is the last commit point.
        payload = self.seed.payload(self.cooldowns)
        _ = self.seed.budget.remaining()
        atomic_replace_bytes(self.cooldowns, payload, 0o600)
        _ = self.seed.budget.remaining()
        super()._replace(source, destination)


def seed_from_v1(
    donor_path: Path, target_cooldowns_path: Path, target_health_path: Path, *,
    now_s: float, donor_checkpoint_path: Path | None = None,
    profile: str | None = None, colour: str | None = None, budget_s: float = DEFAULT_BUDGET_S,
) -> SeedReceipt:
    """Publish cooldowns first, then the sealed bundle. A missing V1 sidecar is valid."""
    budget = CutoverBudget.start(budget_s)
    if not math.isfinite(now_s) or now_s < 0:
        raise ValueError("Invalid SQ snapshot time")
    sidecar = donor_checkpoint_path or Path(f"{donor_path}.sq-checkpoint")
    validate_seed_paths((donor_path, sidecar), (target_cooldowns_path, target_health_path))
    config = SlidingQuarantineConfigAdapter().current()
    mirror, saved, high = _read_donor(donor_path, sidecar, now_s, config)
    boot = _owner(mirror, saved, high)
    checkpoint = saved or _checkpoint(mirror, high, now_s, boot)
    default_profile, default_colour = bundle_identity(target_health_path)
    state = BundleState(
        profile if profile is not None else default_profile,
        colour if colour is not None else default_colour, high, boot, 0,
        checkpoint, mirror.owned, mirror.tombstones, mirror.fence_epoch or 0,
    )
    quotas = {k: v for k, v in mirror.unowned.items() if record_expiry(v) > now_s}
    imported = len(quotas)
    result = _Seed(state, quotas, now_s, budget, config).publish(target_cooldowns_path, target_health_path)
    return SeedReceipt(donor_path, target_cooldowns_path, target_health_path, result.epoch,
                       result.boot_id, result.seal, imported, len(mirror.owned), len(mirror.tombstones))
