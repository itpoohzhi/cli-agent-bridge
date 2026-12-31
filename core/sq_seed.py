# pyright: strict
"""Перенос владения состоянием SQ между поколениями blue/green с проверкой свежести."""
from __future__ import annotations
import json
import math
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import cast
from uuid import uuid4
from core.bridge_env_schema import SQ_THRESHOLD_ENV_DEFAULTS
from core.shared_state_lease import atomic_replace_bytes
from core.sq_bundle_store import BundleState, HealthBundleStore
from core.sq_cache_lock import LockedCacheMirror
from core.sq_checkpoint import CheckpointEntry, CheckpointEnvelope, HealthCheckpointStore
from core.sq_config_adapter import SlidingQuarantineConfigAdapter
from core.sq_file_lock import file_lock
from core.sq_legacy_quota import _CooldownStore  # pyright: ignore[reportPrivateUsage]
from core.sq_mirror_fsm import MirrorSnapshot, Records, generation_high_water_mark, record_expiry, record_stamp
from core.sq_types import ConfigSnapshot, HealthState, PairKey
_BUDGET, _DONOR_AGE, _PROBE_AGE = "BRIDGE_SQ_CUTOVER_BUDGET_S", "BRIDGE_SQ_DONOR_MAX_AGE_S", "BRIDGE_SQ_STALE_PROBE_MAX_AGE_S"
DEFAULT_BUDGET_S = float(SQ_THRESHOLD_ENV_DEFAULTS[_BUDGET])
DEFAULT_DONOR_MAX_AGE_S = DEFAULT_STALE_PROBE_AGE_S = 300.0
_DL_KEYS = ("quarantine_until_s", "penalized_until", "expires_at")
class PresenceStatus(str, Enum):
    PRESENT = "PRESENT"
    ABSENT_OPTIONAL = "ABSENT_OPTIONAL"
    ABSENT_REQUIRED = "ABSENT_REQUIRED"
@dataclass(frozen=True, slots=True)
class StaleProbe:
    pair: str
    state: str
    last_probe_at_s: float
    reason: str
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
    kept_existing: bool = False
    cooldowns_presence: PresenceStatus = PresenceStatus.PRESENT
    archived_paths: tuple[Path, ...] = ()
    stale_probes: tuple[StaleProbe, ...] = ()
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
        if (seconds := self.deadline - time.monotonic()) <= 0:
            raise TimeoutError("SQ cutover budget exhausted")
        return seconds
def _pos_env(name: str, override: float | None, fallback: float) -> float:
    raw = float(os.environ.get(name, fallback)) if override is None else float(override)
    if not math.isfinite(raw) or raw <= 0:
        raise ValueError(f"Invalid SQ threshold: {name}")
    return raw
def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
def _is_reg_single(path: Path) -> bool:
    return (i := _lstat(path)) is not None and stat.S_ISREG(i.st_mode) and i.st_nlink == 1
def classify_path_presence(path: Path, *, required: bool) -> PresenceStatus:
    """Разграничить отсутствие обязательного и опционального файла SQ."""
    if (present := path.exists()) or not required:
        return PresenceStatus.PRESENT if present else PresenceStatus.ABSENT_OPTIONAL
    raise ValueError(f"{PresenceStatus.ABSENT_REQUIRED.value}: {path}")
def _archive_key(path: Path) -> tuple[int, int]:
    base, sep, seq = path.name.rsplit(".superseded.", 1)[-1].partition("_")
    return (int(base), int(seq) if sep else 0) if ".superseded." in path.name and base.isascii() and base.isdigit() and (not sep or (seq.isascii() and seq.isdigit())) else (-1, -1)
def _archive_map(target_path: Path) -> dict[tuple[int, int], Path]:
    return {k: p for p in sorted(target_path.parent.glob(f"{target_path.name}.superseded.*")) if _is_reg_single(p) and (k := _archive_key(p))[0] >= 0}
def _next_archive_key(paths: tuple[Path, ...], ts: float | None) -> tuple[int, int]:
    sec, keys = int(time.time() if ts is None else ts), [k for t in paths for p in t.parent.glob(f"{t.name}.superseded.*") if (k := _archive_key(p))[0] >= 0]
    cur = max(keys, default=(-1, -1))
    return (sec, 0) if (sec, 0) > cur else (cur[0], cur[1] + 1)
def _archive_path(path: Path, key: tuple[int, int]) -> Path:
    return path.with_name(f"{path.name}.superseded.{key[0]}" + ("" if key[1] == 0 else f"_{key[1]}"))
def archive_superseded(path: Path, *, ts: float | None = None, key: tuple[int, int] | None = None) -> Path | None:
    """Атомарно архивировать старый файл кандидата в <name>.superseded.<s>[_<seq>]."""
    if not os.path.lexists(path):
        return None
    if not _is_reg_single(path):
        raise ValueError(f"Unsafe SQ archive source: {path}")
    chosen = _next_archive_key((path,), ts) if key is None else key
    archive = _archive_path(path, chosen)
    while os.path.lexists(archive):
        if key is not None:
            raise FileExistsError(f"SQ archive already exists: {archive}")
        chosen = (chosen[0], chosen[1] + 1)
        archive = _archive_path(path, chosen)
    atomic_replace_bytes(archive, path.read_bytes(), 0o600)
    return archive
def restore_superseded(target_path: Path, archived_path: Path | None = None) -> Path | None:
    """Восстановить свежайший архив .superseded.<s>[_<seq>] для pre-publish отката."""
    cand = archived_path if archived_path is not None else max(_archive_map(target_path).values(), key=_archive_key, default=None)
    if cand is None or not _is_reg_single(cand):
        return None
    atomic_replace_bytes(target_path, cand.read_bytes(), 0o600)
    return cand
def restore_superseded_pair(health_path: Path, cooldowns_path: Path) -> tuple[Path, ...]:
    """Согласованно восстановить архивы пары (health, cooldowns) с общим последним ключом."""
    maps = [(p, _archive_map(p)) for p in (health_path, cooldowns_path)]
    if (latest := max((k for _, m in maps for k in m), default=None)) is None:
        return ()
    cands = [(target, cand) for target, found in maps if (cand := found.get(latest)) is not None]
    for target, cand in cands:
        atomic_replace_bytes(target, cand.read_bytes(), 0o600)
    return tuple(cand for _, cand in cands)
def _max_deadline(record: object) -> float | None:
    if not isinstance(record, Mapping):
        return None
    m = cast(Mapping[str, object], record)
    return max((float(v) for k in _DL_KEYS if isinstance((v := m.get(k)), (int, float)) and not isinstance(v, bool) and math.isfinite(v)), default=None)
def _checkpoint_ts(saved: CheckpointEnvelope | None) -> float | None:
    raw: object = getattr(saved, "saved_at_s", None) if saved is not None else None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if not math.isfinite(raw) or raw < 0:
            raise ValueError("Invalid SQ donor checkpoint timestamp")
        return float(raw)
    return None
def detect_stale_probes(checkpoint: CheckpointEnvelope | None, *, now_s: float, max_probe_age_s: float | None = None) -> tuple[StaleProbe, ...]:
    """Найти LIVE/QUARANTINED записи без свежей пробы без правки состояния."""
    if checkpoint is None:
        return ()
    limit, out = _pos_env(_PROBE_AGE, max_probe_age_s, DEFAULT_STALE_PROBE_AGE_S), list[StaleProbe]()
    for entry in checkpoint.records:
        rs: object = getattr(entry.state, "value", entry.state)
        rp: object = getattr(entry, "last_probe_at_s", 0.0)
        st, pr = (rs if isinstance(rs, str) else str(rs)), (float(rp) if isinstance(rp, (int, float)) and not isinstance(rp, bool) else 0.0)
        why = "missing_probe" if (not math.isfinite(pr) or pr <= 0.0) else ("expired_probe" if now_s - pr > limit else "")
        if st in ("LIVE", "QUARANTINED") and why:
            out.append(StaleProbe(f"{getattr(entry.pair, 'model_id', '')}@{getattr(entry.pair, 'transport_id', '')}", st, pr, why))
    return tuple(out)
def _version_key(state: BundleState) -> tuple[int, int, int, int]:
    seqs = [s[2] for recs in (state.mirror_entries, state.mirror_tombstones) for r in recs.values() if (s := record_stamp(r)) is not None]
    return state.epoch, state.seq, max(seqs, default=0), state.fence_epoch
def _should_replace(donor: BundleState, existing: BundleState, donor_ts: float | None) -> bool:
    if (existing.profile, existing.colour) != (donor.profile, donor.colour):
        raise ValueError("Foreign SQ target bundle")
    if (dv := _version_key(donor)) != (tv := _version_key(existing)):
        return dv > tv
    if existing.seal == donor.seal:
        return False
    if (tts := _checkpoint_ts(existing.checkpoint)) is not None and donor_ts is not None and tts != donor_ts:
        return donor_ts > tts
    raise ValueError("SQ donor/target divergence at same version")
def bundle_identity(path: Path) -> tuple[str, str]:
    """Определить (profile, colour) по каталогу generation/admission."""
    return (path.parent.parent.parent.name, path.parent.parent.name) if path.parent.name == "admission" else ("local", "local")
def validate_seed_paths(sources: tuple[Path, ...], targets: tuple[Path, ...]) -> None:
    """Проверить непересечение путей и безопасность целевых inode."""
    paths = (*sources, *targets, *(Path(f"{p}.lock") for p in (*sources, *targets)))
    if len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("Overlapping SQ storage or lock paths")
    for path in (*targets, *(Path(f"{p}.lock") for p in targets)):
        if os.path.lexists(path) and not _is_reg_single(path):
            raise ValueError(f"Unsafe SQ destination: {path}")
class _SnapshotReader(LockedCacheMirror):
    def snapshot(self) -> MirrorSnapshot:
        before = self.cache_path.stat()
        snapshot, _ = self._read()
        if not os.path.samestat(before, self.cache_path.stat()):
            raise ValueError("SQ cache changed during read")
        return snapshot
class _BundleReader(HealthBundleStore):
    def snapshot(self, now_s: float) -> BundleState:
        state = self._read(now_s)
        if state is None or (state.profile, state.colour) != bundle_identity(self.path):
            raise ValueError("Missing or foreign SQ donor bundle")
        return state
def read_cooldowns(path: Path) -> Records:
    snapshot = _SnapshotReader(path).snapshot()
    if snapshot.owned or snapshot.tombstones or snapshot.fence_epoch is not None:
        raise ValueError("Unexpected SQ state in cooldowns")
    return snapshot.unowned
def merge_legacy_cooldowns(source_cache: Path, target_cache: Path, *, now_s: float) -> None:
    """Перенести действующие сроки квот из опубликованного кандидата в legacy-кэш."""
    records, _ = _CooldownStore(source_cache).load()
    if updates := {k: v for k, v in records.items() if ((dl := _max_deadline(v)) is not None and dl > now_s) or record_expiry(v) > now_s}:
        _ = _CooldownStore(target_cache).save(updates)
def _signature(path: Path) -> tuple[int, ...] | None:
    return (i.st_dev, i.st_ino, i.st_size, i.st_mtime_ns, i.st_ctime_ns) if (i := _lstat(path)) is not None else None
def _read_donor(cache: Path, checkpoint: Path, now: float, config: ConfigSnapshot, max_age_s: float) -> tuple[MirrorSnapshot, CheckpointEnvelope | None, int, int, PresenceStatus]:
    before = _signature(cache), _signature(checkpoint)
    if checkpoint.name.endswith(".v2.json"):
        _ = classify_path_presence(checkpoint, required=True)
        cd_status = classify_path_presence(cache, required=False)
        state = _BundleReader(checkpoint, config=config).snapshot(now)
        mirror = MirrorSnapshot(state.mirror_entries, read_cooldowns(cache) if cd_status is PresenceStatus.PRESENT else {}, state.mirror_tombstones, state.fence_epoch)
        saved, high, seq = state.checkpoint, state.epoch, state.seq
    else:
        _ = classify_path_presence(cache, required=True)
        cd_status, mirror = PresenceStatus.PRESENT, _SnapshotReader(cache).snapshot()
        saved = HealthCheckpointStore(checkpoint, config=config, use_flock=False).load(now)
        high, seq = generation_high_water_mark(mirror), 0
    if before != (_signature(cache), _signature(checkpoint)):
        raise ValueError("SQ donor changed during snapshot")
    if (ts := _checkpoint_ts(saved)) is not None and now - ts > max_age_s:
        raise ValueError(f"SQ donor snapshot too old: {now - ts:.1f}s > {max_age_s:.1f}s")
    return mirror, saved, max(high, saved.epoch if saved else 0), seq, cd_status
def _checkpoint(mirror: MirrorSnapshot, epoch: int, now: float, boot: str) -> CheckpointEnvelope:
    entries = [CheckpointEntry(PairKey(p[0], p[2]), HealthState.QUARANTINED, 0, dl, 0.0, epoch, s[2] if (s := record_stamp(r)) is not None else 0, quarantine_started_at_s=now) for k, r in mirror.owned.items() if (p := k.rpartition("@"))[1] and (dl := _max_deadline(r)) is not None and dl > now]
    return CheckpointEnvelope(boot, epoch, now, tuple(entries))
def _owner(mirror: MirrorSnapshot, saved: CheckpointEnvelope | None, high: int) -> str:
    if saved is not None and saved.epoch == high:
        return saved.boot_id
    stamps = [s[0] for recs in (mirror.owned, mirror.tombstones) for r in recs.values() if (s := record_stamp(r)) is not None and s[1] == high]
    return stamps[0] if stamps else str(uuid4())
@dataclass(frozen=True, slots=True)
class _Seed:
    state: BundleState
    quotas: Records
    now: float
    budget: CutoverBudget
    config: ConfigSnapshot
    donor_ts: float | None
    archive_existing: bool
    archived: list[Path] = field(default_factory=list)
    def publish(self, cooldowns: Path, health: Path) -> tuple[BundleState, bool]:
        for d in {cooldowns.parent, health.parent}:
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(Path(f"{cooldowns}.lock"), file_lock_timeout_s=min(self.config.file_lock_timeout_s, self.budget.remaining()), file_lock_poll_s=self.config.file_lock_poll_s):
            store = _SeedStore(health, cooldowns, self)
            expected = store.sealed(self.state)
            if health.exists():
                if (existing := store.load(self.now)) is None:
                    raise ValueError("Corrupt SQ target bundle")
                if not _should_replace(expected, existing, self.donor_ts):
                    _ = read_cooldowns(cooldowns) if cooldowns.exists() else None
                    return existing, True
            _ = store.save_atomic(expected, file_lock_timeout_s=self.budget.remaining())
            store.file_lock_timeout_s = min(store.file_lock_timeout_s, self.budget.remaining())
            if (restored := store.load(self.now)) is None or restored != expected:
                raise ValueError("SQ bundle read-back mismatch")
            if read_cooldowns(cooldowns) != self.quotas:
                raise ValueError("Cooldown read-back mismatch")
            _ = self.budget.remaining()
            return restored, False
    def payload(self, path: Path) -> bytes:
        items: Records = read_cooldowns(path) if path.exists() else {}
        for key, rec in items.items():
            prev, cur_dl = self.quotas.get(key), _max_deadline(rec)
            prev_dl = _max_deadline(prev)
            if ((cur_dl is not None and (prev_dl is None or cur_dl > prev_dl)) if (cur_dl is not None or prev_dl is not None) else record_expiry(rec) > max(self.now, record_expiry(prev) if prev else 0)):
                self.quotas[key] = rec
        return json.dumps(self.quotas, sort_keys=True, allow_nan=False).encode()
class _SeedStore(HealthBundleStore):
    def __init__(self, path: Path, cooldowns: Path, seed: _Seed) -> None:
        super().__init__(path, config=seed.config, file_lock_timeout_s=seed.budget.remaining())
        self.cooldowns, self.seed = cooldowns, seed
    def _replace(self, source: Path, destination: Path) -> None:
        payload, _ = self.seed.payload(self.cooldowns), self.seed.budget.remaining()
        old_cd = self.cooldowns.read_bytes() if self.cooldowns.exists() else None
        if self.seed.archive_existing and (targets := [p for p, flag in ((destination, destination.exists()), (self.cooldowns, old_cd is not None and old_cd != payload)) if flag]):
            shared_key = _next_archive_key((destination, self.cooldowns), self.seed.now)
            self.seed.archived.extend(s for p in targets if (s := archive_superseded(p, key=shared_key)) is not None)
        if old_cd != payload:
            atomic_replace_bytes(self.cooldowns, payload, 0o600)
        _ = self.seed.budget.remaining()
        super()._replace(source, destination)
def seed_from_v1(donor_path: Path, target_cooldowns_path: Path, target_health_path: Path, *, now_s: float, donor_checkpoint_path: Path | None = None, profile: str | None = None, colour: str | None = None, budget_s: float = DEFAULT_BUDGET_S, fence_fn: Callable[[], None] | None = None, max_snapshot_age_s: float | None = None, archive_existing: bool = True, config: ConfigSnapshot | None = None) -> SeedReceipt:
    """Опубликовать квоты и бандл SQ с защитой свежести, архивацией и диагностикой."""
    budget = CutoverBudget.start(budget_s)
    if not math.isfinite(now_s) or now_s < 0:
        raise ValueError("Invalid SQ snapshot time")
    max_age, probe_age = _pos_env(_DONOR_AGE, max_snapshot_age_s, DEFAULT_DONOR_MAX_AGE_S), _pos_env(_PROBE_AGE, None, DEFAULT_STALE_PROBE_AGE_S)
    sidecar = donor_checkpoint_path or Path(f"{donor_path}.sq-checkpoint")
    validate_seed_paths((donor_path, sidecar), (target_cooldowns_path, target_health_path))
    if fence_fn is not None:
        fence_fn()
    config = SlidingQuarantineConfigAdapter().current() if config is None else config
    mirror, saved, high, seq, cd_status = _read_donor(donor_path, sidecar, now_s, config, max_age)
    boot, (dp, dc) = _owner(mirror, saved, high), bundle_identity(target_health_path)
    state = BundleState(dp if profile is None else profile, dc if colour is None else colour, high, boot, seq, saved or _checkpoint(mirror, high, now_s, boot), mirror.owned, mirror.tombstones, mirror.fence_epoch or 0)
    quotas = {k: v for k, v in mirror.unowned.items() if _max_deadline(v) is not None or record_expiry(v) > now_s}
    seed = _Seed(state, quotas, now_s, budget, config, _checkpoint_ts(saved), archive_existing)
    result, kept = seed.publish(target_cooldowns_path, target_health_path)
    count = len(read_cooldowns(target_cooldowns_path)) if kept and target_cooldowns_path.exists() else (0 if kept else len(quotas))
    return SeedReceipt(donor_path, target_cooldowns_path, target_health_path, result.epoch, result.boot_id, result.seal, count, len(result.mirror_entries), len(result.mirror_tombstones), kept, cd_status, tuple(seed.archived), detect_stale_probes(result.checkpoint, now_s=now_s, max_probe_age_s=probe_age))
