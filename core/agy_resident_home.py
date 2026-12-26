"""Чистая FSM, политика пула, бюджет памяти хоста и приватный HOME резидентных слотов agy."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
from types import MappingProxyType
from typing import Final, Protocol, runtime_checkable
import uuid

from core.agy_clean_home import is_zero_canon_turn
from core.agy_zero_canon import AGY_ZC_AUTH_RELPATHS
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.zero_canon_fs import ensure_private_dir, read_regular_file_nofollow, remove_entry, replace_atomic_0600

__all__ = [
    "HostBudget", "PoolPolicy", "ResidentAffinityKey", "ResidentHomeError", "ResidentHomeStore",
    "SLOT_TRANSITIONS", "SlotEvent", "SlotState", "compute_host_budget", "extract_subagent_id",
    "is_known_owner", "is_zero_canon_turn", "load_pool_policy", "read_free_memory_pct", "read_host_total_mb", "transition_slot",
]

_BYTES_PER_MB: Final[int] = 1024 * 1024
_HOST_PROBE_TIMEOUT_S: Final[float] = 2.0
_FREE_MEM_PCT_RE: Final[re.Pattern[str]] = re.compile(r"System-wide memory free percentage:\s*(\d+)%")
_UNKNOWN_OWNERS: Final[frozenset[str]] = frozenset({"unknown", "anon", "anonymous", "none"})
_REQUIRED_SLOT_DIRS: Final[tuple[str, ...]] = (".config", ".gemini/antigravity-cli/conversations", ".gemini/antigravity-cli/brain")

class ResidentHomeError(RuntimeError):
    """Ошибка подготовки, валидации или удаления приватного HOME слота."""

class SlotState(str, Enum):
    STARTING = "starting"
    IDLE = "idle"
    BUSY = "busy"
    EVICTING = "evicting"
    RETIRED = "retired"

class SlotEvent(str, Enum):
    READY = "ready"
    ACQUIRE = "acquire"
    TURN_DONE = "turn_done"
    EVICT = "evict"
    CRASH = "crash"
    ABORT = "abort"
    REAPED = "reaped"

def _build_slot_transitions() -> Mapping[tuple[SlotState, SlotEvent], tuple[SlotState, tuple[str, ...]]]:
    s, e = SlotState, SlotEvent
    active = (s.STARTING, s.IDLE, s.BUSY)
    table: dict[tuple[SlotState, SlotEvent], tuple[SlotState, tuple[str, ...]]] = {
        (s.STARTING, e.READY): (s.IDLE, ("MARK_READY",)), (s.STARTING, e.ACQUIRE): (s.STARTING, ("REJECT_NOT_READY",)),
        (s.STARTING, e.TURN_DONE): (s.STARTING, ("NOOP_UNEXPECTED",)), (s.IDLE, e.READY): (s.IDLE, ("NOOP_ALREADY_READY",)),
        (s.IDLE, e.ACQUIRE): (s.BUSY, ("BEGIN_TURN",)), (s.IDLE, e.TURN_DONE): (s.IDLE, ("NOOP_NOT_BUSY",)),
        (s.BUSY, e.READY): (s.BUSY, ("NOOP_BUSY",)), (s.BUSY, e.ACQUIRE): (s.BUSY, ("REJECT_ALREADY_BUSY",)),
        (s.BUSY, e.TURN_DONE): (s.IDLE, ("FINISH_TURN",)), (s.EVICTING, e.READY): (s.EVICTING, ("NOOP_EVICTING",)),
        (s.EVICTING, e.ACQUIRE): (s.EVICTING, ("REJECT_EVICTING",)), (s.EVICTING, e.TURN_DONE): (s.EVICTING, ("NOOP_EVICTING",)),
        (s.EVICTING, e.REAPED): (s.RETIRED, ("REMOVE_HOME",)),
        **{(st, ev): (s.EVICTING, ("TERMINATE_SLOT",)) for st in active for ev in (e.EVICT, e.ABORT)},
        **{(st, e.CRASH): (s.EVICTING, ("CLEANUP_CRASHED",)) for st in active},
        **{(st, e.REAPED): (s.RETIRED, ("REMOVE_HOME",)) for st in active},
        **{(s.EVICTING, ev): (s.EVICTING, ("NOOP_ALREADY_EVICTING",)) for ev in (e.EVICT, e.CRASH, e.ABORT)},
        **{(s.RETIRED, ev): (s.RETIRED, ("NOOP_RETIRED",)) for ev in e},
    }
    return MappingProxyType(table)

SLOT_TRANSITIONS: Final[Mapping[tuple[SlotState, SlotEvent], tuple[SlotState, tuple[str, ...]]]] = _build_slot_transitions()

def transition_slot(state: SlotState, event: SlotEvent, current_epoch: int, event_epoch: int) -> tuple[SlotState, tuple[str, ...]]:
    if event_epoch != current_epoch:
        return state, ("NOOP_STALE_EPOCH",)
    return SLOT_TRANSITIONS[(state, event)]

def _check_pos(name: str, value: int | float) -> None:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")

@dataclass(frozen=True, slots=True)
class PoolPolicy:
    max_slots: int = 20
    ttl_s: float = 3600.0
    max_turns: int = 25
    slot_idle_s: float = 600.0
    turn_idle_s: float = 300.0
    max_rss_mb: int = 512
    min_free_mem_pct: int = 20
    frame_clamp_bytes: int = HARD_FRAME_CLAMP_BYTES
    reap_timeout_s: float = 2.0

    def __post_init__(self) -> None:
        for name, val in (
            ("max_slots", self.max_slots), ("ttl_s", self.ttl_s), ("max_turns", self.max_turns), ("slot_idle_s", self.slot_idle_s),
            ("turn_idle_s", self.turn_idle_s), ("max_rss_mb", self.max_rss_mb), ("frame_clamp_bytes", self.frame_clamp_bytes), ("reap_timeout_s", self.reap_timeout_s),
        ):
            _check_pos(name, val)
        if isinstance(self.min_free_mem_pct, bool) or not (0 <= self.min_free_mem_pct <= 99):
            raise ValueError(f"min_free_mem_pct must be in 0..99, got {self.min_free_mem_pct!r}")

    def evaluate_eviction(self, *, turns: int, age_s: float, idle_s: float, rss_mb: int) -> tuple[str, ...]:
        checks = (("max_turns", turns >= self.max_turns), ("ttl_s", age_s >= self.ttl_s), ("slot_idle_s", idle_s >= self.slot_idle_s), ("max_rss_mb", rss_mb >= self.max_rss_mb))
        return tuple(reason for reason, hit in checks if hit)

def _parse_int_env(env: Mapping[str, str], key: str, default: int, min_val: int, max_val: int | None = None) -> int:
    try:
        val = int(env.get(key, "").strip())
    except ValueError:
        return default
    return default if val < min_val or (max_val is not None and val > max_val) else val

def _parse_float_env(env: Mapping[str, str], key: str, default: float) -> float:
    try:
        val = float(env.get(key, "").strip())
    except ValueError:
        return default
    return val if math.isfinite(val) and val > 0.0 else default

def load_pool_policy(env: Mapping[str, str]) -> PoolPolicy:
    d = PoolPolicy()
    return PoolPolicy(
        max_slots=_parse_int_env(env, "AGY_RESIDENT_MAX_SLOTS", d.max_slots, 1), ttl_s=_parse_float_env(env, "AGY_RESIDENT_TTL_S", d.ttl_s),
        max_turns=_parse_int_env(env, "AGY_RESIDENT_MAX_TURNS", d.max_turns, 1), slot_idle_s=_parse_float_env(env, "AGY_RESIDENT_IDLE_TIMEOUT_S", d.slot_idle_s),
        turn_idle_s=_parse_float_env(env, "AGY_RESIDENT_TURN_IDLE_S", d.turn_idle_s), max_rss_mb=_parse_int_env(env, "AGY_RESIDENT_MAX_RSS_MB", d.max_rss_mb, 1),
        min_free_mem_pct=_parse_int_env(env, "AGY_RESIDENT_MIN_FREE_MEM_PCT", d.min_free_mem_pct, 0, 99),
    )

@dataclass(frozen=True, slots=True)
class HostBudget:
    total_mb: int
    free_pct: int
    headroom_mb: int
    legacy_os_reserve_mb: int
    max_total_resident_mb: int
    reserved_mb: int
    can_admit: bool

def _run_probe(cmd: list[str]) -> str | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_HOST_PROBE_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None

def read_host_total_mb() -> int:
    raw = (_run_probe(["sysctl", "-n", "hw.memsize"]) or "").strip()
    if raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw) // _BYTES_PER_MB
    try:
        pages, psize = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return 0
    return (pages * psize) // _BYTES_PER_MB if pages > 0 and psize > 0 else 0

def read_free_memory_pct() -> int:
    out = _run_probe(["memory_pressure"])
    match = _FREE_MEM_PCT_RE.search(out) if out is not None else None
    pct = int(match.group(1)) if match is not None else -1
    return pct if 0 <= pct <= 100 else 0

def compute_host_budget(policy: PoolPolicy, total_mb: int, free_pct: int, live_slots: int) -> HostBudget:
    safe_total, safe_free, safe_live = max(0, total_mb), max(0, min(100, free_pct)), max(0, live_slots)
    headroom_mb = max(0, int(safe_total * (safe_free - policy.min_free_mem_pct) / 100))
    legacy_os_reserve_mb = headroom_mb - (headroom_mb // 2)
    max_total_resident_mb = min(policy.max_slots * policy.max_rss_mb, headroom_mb // 2)
    reserved_mb = safe_live * policy.max_rss_mb
    can_admit = (safe_free > policy.min_free_mem_pct) and (safe_live < policy.max_slots) and (reserved_mb + policy.max_rss_mb <= max_total_resident_mb)
    return HostBudget(safe_total, safe_free, headroom_mb, legacy_os_reserve_mb, max_total_resident_mb, reserved_mb, can_admit)

@dataclass(frozen=True, slots=True)
class ResidentAffinityKey:
    owner_hash: str
    subagent_id: str
    model: str
    effort: str
    profile_tag: str = "standard"

    def canonical_key(self) -> str:
        return json.dumps([self.owner_hash, self.subagent_id, self.model, self.effort, self.profile_tag], separators=(",", ":"), ensure_ascii=False)

    def key_digest(self) -> str:
        return hashlib.sha256(self.canonical_key().encode("utf-8")).hexdigest()[:32]

def is_known_owner(owner_hash: str) -> bool:
    norm = owner_hash.strip().lower()
    return bool(norm) and norm not in _UNKNOWN_OWNERS

@runtime_checkable
class _HeaderItems(Protocol):
    def items(self) -> Iterable[tuple[object, object]]: ...

@runtime_checkable
class _HeaderGetter(Protocol):
    def get(self, key: str) -> object: ...

def _strip_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""

def extract_subagent_id(ctx: object) -> str:
    direct = _strip_str(getattr(ctx, "subagent_id", ""))
    if direct:
        return direct
    handler: object = getattr(ctx, "handler", None)
    headers: object = getattr(handler, "headers", None) if handler is not None else None
    if isinstance(headers, _HeaderItems):
        for raw_key, raw_val in headers.items():
            if isinstance(raw_key, str) and raw_key.lower() == "x-subagent-id":
                return _strip_str(raw_val)
        return ""
    return _strip_str(headers.get("X-Subagent-Id")) if isinstance(headers, _HeaderGetter) else ""

def _ensure_private_tree(base: Path, rel_dir: Path) -> None:
    cur = base
    for part in rel_dir.parts:
        cur = cur / part
        ensure_private_dir(cur, 0o700)

def _copy_single_auth_file(source_home: Path, slot_dir: Path, rel_str: str) -> bool:
    rel, src = Path(rel_str), source_home
    for part in rel.parts:
        src = src / part
        if src.is_symlink():
            raise ResidentHomeError(f"symlink forbidden in auth path: {src}")
    if not src.exists():
        return False
    if rel.parent != Path("."):
        _ensure_private_tree(slot_dir, rel.parent)
    dst = slot_dir / rel
    if dst.is_symlink():
        raise ResidentHomeError(f"symlink destination forbidden: {dst}")
    replace_atomic_0600(dst, read_regular_file_nofollow(src))
    return True

def _safe_remove(path: Path) -> None:
    try:
        remove_entry(path)
    except (OSError, RuntimeError):
        pass

class ResidentHomeStore:
    """Хранилище приватных non-ZC HOME каталогов резидентных слотов."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root

    def prepare_slot_home(self, key: ResidentAffinityKey, generation: int, source_home: Path) -> Path:
        if generation < 0 or source_home.is_symlink() or not source_home.is_dir():
            raise ResidentHomeError(f"invalid generation={generation} or source_home={source_home}")
        try:
            ensure_private_dir(self.root, 0o700)
        except (OSError, RuntimeError) as exc:
            raise ResidentHomeError(f"failed to prepare root {self.root}: {exc}") from exc
        slot_dir = self.root / f"slot-{key.key_digest()}-{generation}-{uuid.uuid4().hex[:12]}"
        if slot_dir.is_symlink():
            raise ResidentHomeError(f"slot_dir must not be a symlink: {slot_dir}")
        try:
            slot_dir.mkdir(mode=0o700, exist_ok=False)
            os.chmod(slot_dir, 0o700)
            self._populate_slot_home(slot_dir, source_home)
        except Exception as exc:
            _safe_remove(slot_dir)
            if isinstance(exc, ResidentHomeError):
                raise
            raise ResidentHomeError(f"failed to prepare slot home {slot_dir}: {exc}") from exc
        return slot_dir

    def remove_slot_home(self, home_path: Path) -> None:
        if home_path.is_symlink() or home_path.parent != self.root:
            raise ResidentHomeError(f"slot home must be direct non-symlink child of root: {home_path}")
        root_res, target_res = self.root.resolve(strict=False), home_path.resolve(strict=False)
        if target_res == root_res or not target_res.is_relative_to(root_res):
            raise ResidentHomeError(f"slot home outside root: {home_path}")
        try:
            remove_entry(home_path)
        except (OSError, RuntimeError) as exc:
            raise ResidentHomeError(f"failed to remove slot home {home_path}: {exc}") from exc

    def _populate_slot_home(self, slot_dir: Path, source_home: Path) -> None:
        copied = sum(1 for rel in AGY_ZC_AUTH_RELPATHS if _copy_single_auth_file(source_home, slot_dir, rel))
        if copied == 0:
            raise ResidentHomeError(f"no auth files copied from {source_home}")
        for rel_dir in _REQUIRED_SLOT_DIRS:
            _ensure_private_tree(slot_dir, Path(rel_dir))
