from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from adapters.agy_cid_binding import (
    AgyCidBinder, BindRequest, CidProvenance, extract_trusted_control_cid, resolve_conversations_dir,
)
from adapters.agy_reasoning_runner import AgyReasoningRunner, RunnerConfig, evaluate_sqlite_reasoning_policy
from adapters.agy_sqlite_ro import MaxIdxResult, SqliteReadStatus, read_sqlite_max_idx
from adapters.stdio_drivers.agy_pool_eligibility import log_pool_retire
from core.agy_reasoning_flags import SqliteReasoningFlagDecision
from core.agy_reasoning_fsm import EmitReasoningDelta, FsmEffect

MaxIdxFn = Callable[[Path, Path | None], MaxIdxResult]
PolicyEvalFn = Callable[[], SqliteReasoningFlagDecision]

def _probe(db_path: Path, conv_dir: Path | None) -> MaxIdxResult:
    return read_sqlite_max_idx(db_path, conv_dir=conv_dir)

@dataclass(frozen=True, slots=True)
class ResumeFloor:
    start_idx: int
    generation: int
    epoch: int
    cid: str
    db_identity: tuple[int, int] | None

@dataclass(frozen=True, slots=True)
class WarmPrepDecision:
    allowed: bool
    lane_enabled: bool
    retire_slot: bool
    reason: str
    floor: ResumeFloor | None = None

@dataclass(slots=True)
class SlotReasoningState:
    home_dir: Path
    binder: AgyCidBinder = field(default_factory=AgyCidBinder)
    cid: str = ""
    generation: int = 0
    t1_final_max_idx: int | None = None
    t1_clean_terminal: bool = False
    t1_reader_joined: bool = True
    t1_delivered_texts: frozenset[str] = field(default_factory=frozenset)
    db_identity: tuple[int, int] | None = None
    lane_poisoned: bool = False
    active_readers: list[AgyReasoningRunner] = field(default_factory=list)
    preexisting_dbs: frozenset[str] | None = None
    snapshot_failed: bool = False

    def conv_dir(self) -> Path | None:
        return resolve_conversations_dir({"HOME": str(self.home_dir)}, is_zero_canon=False)

    def prune_finalized_readers(self) -> None:
        self.active_readers[:] = [r for r in self.active_readers if not r.is_finalized]

    def all_readers_finalized(self) -> bool:
        return all(r.is_finalized for r in self.active_readers)

def read_db_identity(db_path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(db_path)
        return st.st_dev, st.st_ino
    except OSError:
        return None

def verify_floor_unchanged(
    state: SlotReasoningState, floor: ResumeFloor, *, max_idx_fn: MaxIdxFn | None = None,
) -> bool:
    if state.lane_poisoned:
        return False
    conv_dir = state.conv_dir()
    if conv_dir is None:
        state.lane_poisoned = True
        return False
    path = conv_dir / f"{floor.cid}.db"
    res = (max_idx_fn or _probe)(path, conv_dir)
    if res.status is not SqliteReadStatus.OK or res.max_idx != floor.start_idx - 1:
        state.lane_poisoned = True
        return False
    cur_id = read_db_identity(path)
    if floor.db_identity is not None and cur_id != floor.db_identity:
        state.lane_poisoned = True
        return False
    return True

def prepare_warm_turn(
    state: SlotReasoningState, epoch: int, *, policy_eval: PolicyEvalFn | None = None, max_idx_fn: MaxIdxFn | None = None,
) -> WarmPrepDecision:
    def reject(reason: str, *, poison: bool = False) -> WarmPrepDecision:
        state.lane_poisoned |= poison
        return WarmPrepDecision(False, False, True, reason)
    if state.lane_poisoned:
        return reject("lane_poisoned")
    if policy_eval is not None and not policy_eval().enabled:
        if not state.all_readers_finalized():
            return reject("prev_reader_unjoined")
        return WarmPrepDecision(True, False, False, "sqlite_disabled")
    if not state.t1_clean_terminal:
        return reject("prev_turn_not_clean")
    state.prune_finalized_readers()
    if not state.t1_reader_joined or any(r.is_reader_alive() for r in state.active_readers):
        return reject("prev_reader_unjoined")
    if not state.cid:
        return WarmPrepDecision(True, False, False, "no_bound_cid")
    if state.t1_final_max_idx is None:
        return reject("missing_t1_max_idx", poison=True)
    conv_dir = state.conv_dir()
    if conv_dir is None:
        return reject("unsafe_conv_dir", poison=True)
    path = conv_dir / f"{state.cid}.db"
    res = (max_idx_fn or _probe)(path, conv_dir)
    if res.status is not SqliteReadStatus.OK or res.max_idx is None:
        return reject(f"prewrite_{res.status.value}", poison=True)
    identity = read_db_identity(path)
    if state.db_identity is not None and identity != state.db_identity:
        return reject("db_identity_changed", poison=True)
    if res.max_idx != state.t1_final_max_idx:
        return reject("late_commit_detected", poison=True)
    floor = ResumeFloor(res.max_idx + 1, state.generation + 1, epoch, state.cid, identity)
    return WarmPrepDecision(True, True, False, "ok", floor=floor)

def snapshot_preexisting_dbs(state: SlotReasoningState) -> None:
    """Record database names before spawning the slot's worker."""
    state.preexisting_dbs = None
    state.snapshot_failed = True
    try:
        conv_dir = state.conv_dir()
        if conv_dir is None or not conv_dir.is_dir():
            return
        with os.scandir(conv_dir) as it:
            names = frozenset(entry.name for entry in it if entry.name.endswith(".db"))
    except OSError:
        return
    state.preexisting_dbs = names
    state.snapshot_failed = False


class PoolReasoningLane:
    def __init__(
        self, state: SlotReasoningState, *, epoch: int, on_emit: Callable[[str], bool],
        policy_eval: PolicyEvalFn | None = None, max_idx_fn: MaxIdxFn | None = None,
        runner_config: RunnerConfig | None = None, warm_floor: ResumeFloor | None = None,
    ) -> None:
        self._state, self._on_emit, self._floor = state, on_emit, warm_floor
        self._policy, self._max_idx_fn = policy_eval or evaluate_sqlite_reasoning_policy, max_idx_fn or _probe
        self._cfg, self._turn_id = runner_config or RunnerConfig(), f"pool-{epoch}-{uuid4().hex}"
        self._runner: AgyReasoningRunner | None = None
        self._cid, self._generation = "", 0
        self._barrier_closed = self._drained = self._joined = False
        self._retire_required = self._late_commit_detected = False
        self._delivered_by_idx: dict[int, str] = {}
        self._step_buf: dict[int, str] = {}

    @property
    def active(self) -> bool:
        return self._runner is not None and not self._barrier_closed and not self._state.lane_poisoned
    @property
    def retire_required(self) -> bool: return self._retire_required
    @property
    def late_commit_detected(self) -> bool: return self._late_commit_detected
    @property
    def joined(self) -> bool: return self._joined
    @property
    def cid(self) -> str: return self._cid
    @property
    def floor(self) -> ResumeFloor | None: return self._floor
    @property
    def generation(self) -> int: return self._generation
    @property
    def runner(self) -> AgyReasoningRunner | None: return self._runner

    def _is_enabled(self) -> bool:
        return self._policy().enabled

    def _poison(self, reason: str) -> None:
        self._state.lane_poisoned = self._retire_required = True
        log_pool_retire(reason, "lane")
        if not self._drained:
            self.cancel("stale_generation" if reason == "stale_generation_or_idx" else reason)

    def verify_pre_write(self) -> bool:
        floor = self._floor
        return floor is None or verify_floor_unchanged(self._state, floor, max_idx_fn=self._max_idx_fn)

    def start_warm(self) -> bool:
        return self._floor is not None and (self.active or self._arm(self._floor.cid))

    def _arm(self, cid: str) -> bool:
        if self._barrier_closed or self._state.lane_poisoned or not self._is_enabled():
            return False
        conv_dir, floor = self._state.conv_dir(), self._floor
        if conv_dir is None:
            self._poison("unsafe_conv_dir")
            return False
        gen = floor.generation if floor else self._state.generation + 1
        runner = AgyReasoningRunner(self._cfg, self._handle_effects, self._state.binder, self._policy)
        req = BindRequest(
            turn_id=self._turn_id, cid=cid, conv_dir=conv_dir, generation=gen,
            provenance=CidProvenance.PRE_SPAWN_RESUME if floor else CidProvenance.NATIVE_CONTROL_FRAME,
            watermark=floor.start_idx if floor else 0, is_resumed=floor is not None,
            is_zero_canon=False, is_ephemeral=False,
            preexisting_db_exists=floor is not None or (
                True
                if self._state.snapshot_failed
                else (conv_dir / f"{cid}.db").exists()
                if self._state.preexisting_dbs is None
                else f"{cid}.db" in self._state.preexisting_dbs
            ),
        )
        if not runner.arm(req, initial_generation=gen):
            self._poison("warm_arm_failed" if floor else "cold_arm_failed")
            return False
        self._state.active_readers.append(runner)
        self._runner, self._cid, self._generation = runner, cid, gen
        runner.start()
        return True

    def observe_control_line(self, raw_line: str, decoded_raw: Mapping[str, object] | None) -> None:
        cid = extract_trusted_control_cid(decoded_raw) if decoded_raw is not None else None
        bound = self._floor.cid if self._floor else self._cid
        if cid and not bound:
            self._arm(cid)
        elif cid and cid != bound:
            self._poison("cid_conflict")

    def _handle_effects(self, effects: tuple[FsmEffect, ...]) -> None:
        for eff in effects:
            if self._barrier_closed or self._state.lane_poisoned:
                return
            if not isinstance(eff, EmitReasoningDelta):
                continue
            idx, text, floor = eff.idx, eff.text, self._floor
            step = self._delivered_by_idx.get(idx, "") + text
            if floor:
                if eff.generation != floor.generation or idx < floor.start_idx:
                    self._poison("stale_generation_or_idx")
                    return
                clean = step.strip()
                if clean and (
                    clean in self._state.t1_delivered_texts
                    or (
                        len(clean) >= 16
                        and idx not in self._step_buf
                        and any(p.startswith(clean) for p in self._state.t1_delivered_texts)
                    )
                ):
                    self._late_commit_detected = True
                    self._poison("late_commit_guard")
                    return
                if len(clean) >= 16:
                    self._step_buf[idx] = clean
            self._delivered_by_idx[idx] = step
            if not self._on_emit(text):
                self.cancel("client_disconnected")
                return

    def cancel(self, reason: str = "cancelled") -> None:
        self._barrier_closed = True
        if self._runner is not None:
            self._runner.cancel(reason)

    def drain_and_close(self, *, allow_final_drain: bool = True) -> bool:
        if not self._drained:
            self._joined = self._runner is None or self._runner.stop_and_drain(allow_final_drain=allow_final_drain)
            self._drained = self._barrier_closed = True
            self._retire_required |= not self._joined
        return self._joined

    def record_turn_outcome(self, *, clean_terminal: bool) -> None:
        s = self._state
        s.t1_reader_joined = self._joined
        s.t1_clean_terminal = clean_terminal and self._joined and not self._retire_required and not s.lane_poisoned
        if not s.t1_clean_terminal:
            s.t1_final_max_idx = None
            return
        if not self._cid:
            return
        conv_dir = s.conv_dir()
        if conv_dir is not None:
            path = conv_dir / f"{self._cid}.db"
            res = self._max_idx_fn(path, conv_dir)
            if res.status is SqliteReadStatus.OK and res.max_idx is not None:
                s.cid, s.generation, s.t1_final_max_idx = self._cid, self._generation, res.max_idx
                s.db_identity = read_db_identity(path)
                s.t1_delivered_texts = frozenset(v.strip() for v in self._delivered_by_idx.values() if v.strip())
                s.prune_finalized_readers()
                return
            if res.status is SqliteReadStatus.MISSING and not self._delivered_by_idx:
                s.t1_clean_terminal, s.t1_final_max_idx, s.cid = True, None, ""
                return
        self._poison("postdrain_max_idx_failed")
        s.t1_clean_terminal, s.t1_final_max_idx = False, None
