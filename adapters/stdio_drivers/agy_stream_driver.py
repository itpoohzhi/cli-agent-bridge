"""Агент-агностичный резидентный пул agy поверх NDJSON stream-json (Волна W2)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time

from adapters.stdio_drivers.agy_config import load_agy_resident_config
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_pool_eligibility import EligibilityDecision, PoolAction, classify_eligibility, log_pool_decision
from adapters.stdio_drivers.agy_pool_session import PoolFrame, PoolTurnStream, checkpoint_for, cold_frame, turn_fingerprint, warm_frame
from adapters.stdio_drivers.agy_stream_transport import NdjsonLineBuffer, SubprocessWorkerTransport, TransportFactory, WorkerTransport, is_cancelled
from core.agy_conversation_store import PromptCheckpoint
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore, SlotEvent, SlotState, compute_host_budget, read_free_memory_pct, read_host_total_mb, transition_slot
from core.backend_adapter import StreamSink, TurnContext, TurnResult
__all__ = ("EligibilityDecision", "NdjsonLineBuffer", "PoolDeps", "ResidentAgyPool", "SubprocessWorkerTransport", "WorkerTransport", "classify_eligibility")
_LOG = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class PoolDeps:
    transport_factory: TransportFactory | None = None
    driver: AgyStreamJsonDriver | None = None
    clock: Callable[[], float] = time.monotonic
    free_mem_fn: Callable[[], int] = read_free_memory_pct
    total_mem_fn: Callable[[], int] = read_host_total_mb
    base_env: Mapping[str, str] = field(default_factory=dict)
    source_home: Path | None = None

@dataclass(slots=True)
class _Slot:
    key: ResidentAffinityKey
    generation: int
    epoch: int
    state: SlotState
    transport: WorkerTransport
    home_dir: Path
    created_at: float
    last_used_at: float
    spawn_cwd: str = ""
    spawn_env_digest: str = ""
    turns: int = 0
    last_fingerprint: str = ""
    last_checkpoint: PromptCheckpoint | None = None
    spawn_shape_fp: str = ""
    retired: bool = False
    teardown_started: bool = False
    emit_lock: threading.Lock = field(default_factory=threading.Lock)

def _env_digest(fwd_env: Mapping[str, str] | None) -> str:
    items = sorted((k, v) for k, v in (fwd_env or {}).items())
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

def _xdg_env(home_dir: Path) -> dict[str, str]:
    return {"HOME": str(home_dir), "XDG_CONFIG_HOME": str(home_dir / ".config"), "XDG_DATA_HOME": str(home_dir / ".local/share"), "XDG_STATE_HOME": str(home_dir / ".local/state"), "XDG_CACHE_HOME": str(home_dir / ".cache")}

class ResidentAgyPool:
    """Lazy резидентный пул с единым владельцем teardown и резервом до завершения reap."""

    def __init__(
        self, launcher_path: str, home_store: ResidentHomeStore, *,
        policy: PoolPolicy | None = None, deps: PoolDeps | None = None,
    ) -> None:
        self._launcher_path, self._home_store = launcher_path, home_store
        self._policy = policy if policy is not None else PoolPolicy()
        self._deps = deps if deps is not None else PoolDeps()
        self._base_env = dict(self._deps.base_env)
        self._driver = self._deps.driver if self._deps.driver is not None else AgyStreamJsonDriver(load_agy_resident_config(self._base_env))
        self._lock, self._slots = threading.RLock(), dict[str, _Slot]()
        self._reap_cond = threading.Condition(self._lock)
        self._reaping_count, self._gen_seq, self._epoch_seq, self._drain_gen, self._draining, self._enabled = 0, 0, 0, 0, False, True

    def has_unreaped(self) -> bool:
        with self._lock:
            return self._reaping_count > 0
    def set_enabled(self, enabled: bool) -> int:
        with self._lock:
            self._enabled = enabled
            victims = [] if enabled else [s for s in list(self._slots.values()) if s.state is not SlotState.BUSY and self._claim_teardown(s)]
        for slot in victims:
            self._finish_teardown(slot)
        return len(victims)
    def begin_drain(self) -> tuple[int, int]:
        with self._lock:
            self._draining, self._drain_gen = True, self._drain_gen + 1
            return self._drain_gen, self.active_count()
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._slots.values() if s.state is SlotState.BUSY)
    def retire_idle(self) -> int:
        return self.set_enabled(False)

    def shutdown(self) -> None:
        with self._lock:
            self._draining, self._enabled = True, False
            victims = [s for s in list(self._slots.values()) if self._claim_teardown(s)]
        for slot in victims:
            self._finish_teardown(slot)
        deadline = time.monotonic() + max(0.05, self._policy.reap_timeout_s)
        with self._lock:
            while self._reaping_count > 0 and (rem := deadline - time.monotonic()) > 0.0:
                self._reap_cond.wait(timeout=rem)
    def abort_turn(self, key: ResidentAffinityKey, epoch: int) -> bool:
        with self._lock:
            slot = self._slots.get(key.canonical_key())
            if slot is None or slot.retired:
                return False
            _, effects = transition_slot(slot.state, SlotEvent.ABORT, slot.epoch, epoch)
            if "NOOP_STALE_EPOCH" in effects or not self._claim_teardown(slot):
                return False
        self._finish_teardown(slot)
        return True
    def _claim_teardown(self, slot: _Slot) -> bool:
        if slot.teardown_started:
            return False
        slot.teardown_started, slot.retired = True, True
        slot.state, _ = transition_slot(slot.state, SlotEvent.REAPED, slot.epoch, slot.epoch)
        self._slots.pop(slot.key.canonical_key(), None)
        self._reaping_count += 1
        return True

    def _finish_teardown(self, slot: _Slot) -> bool:
        dead, locked = False, False
        try:
            locked = slot.emit_lock.acquire(timeout=min(0.25, self._policy.reap_timeout_s))
            dead = slot.transport.terminate_group(self._policy.reap_timeout_s)
            if dead:
                try:
                    self._home_store.remove_slot_home(slot.home_dir)
                except (ResidentHomeError, OSError):
                    pass
            else:
                _LOG.warning("resident_pgid_not_confirmed_dead pgid=%s", slot.transport.pgid)
        except Exception as exc:
            _LOG.warning("resident_teardown_error pgid=%s err=%s", slot.transport.pgid, type(exc).__name__)
        finally:
            if locked:
                slot.emit_lock.release()
            with self._lock:
                self._reaping_count = max(0, self._reaping_count - int(dead))
                self._reap_cond.notify_all()
        return dead
    def _owns_slot(self, slot: _Slot, epoch: int) -> bool:
        with self._lock:
            return self._slots.get(slot.key.canonical_key()) is slot and slot.epoch == epoch and not slot.retired
    def _source_home(self) -> Path:
        if self._deps.source_home is not None:
            return self._deps.source_home
        return Path(self._base_env.get("AGY_REAL_HOME") or os.environ.get("AGY_REAL_HOME") or self._base_env.get("HOME") or str(Path.home())).expanduser()
    def _create_slot(self, key: ResidentAffinityKey, ctx: TurnContext, gen: int, fingerprint: str) -> _Slot | None:
        try:
            home_dir = self._home_store.prepare_slot_home(key, gen, self._source_home())
        except (ResidentHomeError, OSError):
            return None
        opts: dict[str, object] = {"model": ctx.target_model or ctx.model, "effort": ctx.effort}
        argv = self._driver.build_argv([self._launcher_path], opts)
        env = self._driver.build_env({**self._base_env, **(ctx.fwd_env or {}), **_xdg_env(home_dir)})
        factory = self._deps.transport_factory
        try:
            transport = factory(argv, env, ctx.cwd or None) if factory else SubprocessWorkerTransport(argv, env, ctx.cwd or None)
        except OSError:
            self._home_store.remove_slot_home(home_dir)
            return None
        except RuntimeError:
            self._reaping_count += 1
            return None
        now, self._epoch_seq = self._deps.clock(), self._epoch_seq + 1
        st, _ = transition_slot(SlotState.STARTING, SlotEvent.READY, self._epoch_seq, self._epoch_seq)
        st, _ = transition_slot(st, SlotEvent.ACQUIRE, self._epoch_seq, self._epoch_seq)
        return _Slot(key, gen, self._epoch_seq, st, transport, home_dir, now, now, ctx.cwd, _env_digest(ctx.fwd_env), spawn_shape_fp=fingerprint)
    def _is_expired(self, slot: _Slot, now: float) -> bool:
        return slot.retired or not slot.transport.alive() or bool(self._policy.evaluate_eviction(turns=slot.turns, age_s=now - slot.created_at, idle_s=now - slot.last_used_at, rss_mb=slot.transport.rss_mb()))

    def _sweep_expired(self, now: float, skip_key: str) -> list[_Slot]:
        return [s for sk, s in list(self._slots.items()) if sk != skip_key and s.state is not SlotState.BUSY and self._is_expired(s, now) and self._claim_teardown(s)]
    def _try_reuse_or_evict(self, ctx: TurnContext, slot_key: str, now: float) -> tuple[_Slot | None, list[_Slot], int]:
        victims = self._sweep_expired(now, slot_key)
        slot = self._slots.get(slot_key)
        if slot is None or slot.state is SlotState.BUSY:
            return None, victims, (-1 if slot is not None else self._gen_seq + 1)
        if slot.spawn_cwd != ctx.cwd or slot.spawn_env_digest != _env_digest(ctx.fwd_env) or self._is_expired(slot, now):
            if self._claim_teardown(slot):
                victims.append(slot)
            return None, victims, slot.generation + 1
        self._epoch_seq += 1
        slot.state, _ = transition_slot(slot.state, SlotEvent.ACQUIRE, self._epoch_seq, self._epoch_seq)
        slot.epoch, slot.last_used_at = self._epoch_seq, now
        return slot, victims, slot.generation

    def _admit_new(self, key: ResidentAffinityKey, ctx: TurnContext, next_gen: int, fingerprint: str) -> _Slot | None:
        slot_key = key.canonical_key()
        with self._lock:
            if self._draining or not self._enabled or slot_key in self._slots:
                return None
            live = len(self._slots) + self._reaping_count
            if not compute_host_budget(self._policy, self._deps.total_mem_fn(), self._deps.free_mem_fn(), live).can_admit:
                return None
            self._gen_seq = max(self._gen_seq, next_gen)
            slot = self._create_slot(key, ctx, self._gen_seq, fingerprint)
            if slot is not None:
                self._slots[slot_key] = slot
            return slot

    def _acquire_slot(self, key: ResidentAffinityKey, ctx: TurnContext, fingerprint: str) -> tuple[_Slot | None, PoolAction, PoolFrame]:
        with self._lock:
            if self._draining or not self._enabled:
                return None, "fallback", PoolFrame("draining" if self._draining else "disabled")
            reused, victims, next_gen = self._try_reuse_or_evict(ctx, key.canonical_key(), self._deps.clock())
        for v in victims:
            self._finish_teardown(v)
        if next_gen < 0:
            return None, "fallback", PoolFrame("slot_busy")
        retry = None
        if reused is not None:
            retry = PoolFrame("shape_changed")
            if reused.turns > 0 and fingerprint == reused.spawn_shape_fp:
                retry = warm_frame(ctx, self._driver, self._policy, fingerprint, reused.last_fingerprint, reused.last_checkpoint)
            if retry.frame:
                return reused, "hit_reuse", retry
            if not self._retire(reused):
                return None, "fallback", PoolFrame("slot_reap_unconfirmed", delta_len=retry.delta_len)
            next_gen += 1
        cold = cold_frame(ctx, self._driver, self._policy)
        if not cold.frame:
            return None, "fallback", retry if retry is not None and retry.reason == "delta_frame_oversize" else cold
        slot = self._admit_new(key, ctx, next_gen, fingerprint)
        if slot is None:
            return None, "fallback", PoolFrame("slot_unavailable")
        if retry is not None:
            return slot, "retire_respawn", replace(cold, reason=retry.reason, delta_len=retry.delta_len)
        return slot, "hit_cold", cold

    def _retire(self, slot: _Slot) -> bool:
        with self._lock:
            claimed = self._claim_teardown(slot)
        return claimed and self._finish_teardown(slot)

    def _release(self, slot: _Slot, epoch: int, fingerprint: str, checkpoint: PromptCheckpoint | None) -> tuple[bool, bool]:
        with self._lock:
            if not (self._slots.get(slot.key.canonical_key()) is slot and slot.epoch == epoch and not slot.retired):
                return False, False
            if self._enabled and not self._draining and checkpoint is not None:
                slot.last_fingerprint, slot.last_checkpoint = fingerprint, checkpoint
                slot.turns += 1
                slot.last_used_at = self._deps.clock()
                slot.state, _ = transition_slot(slot.state, SlotEvent.TURN_DONE, epoch, epoch)
                return True, False
            return True, self._claim_teardown(slot)

    def _execute_on_slot(self, slot: _Slot, ctx: TurnContext, frame: bytes, sse_writer: StreamSink | None, fingerprint: str) -> TurnResult:
        stream, epoch = None, slot.epoch
        try:
            stream = PoolTurnStream(ctx, sse_writer, slot.emit_lock, partial(self._owns_slot, slot, epoch))
            idle_s = max(0.05, float(ctx.idle_timeout_s or self._policy.turn_idle_s))
            stream.read(self._driver, slot.transport, frame, idle_s)
            result = stream.finish()
            checkpoint = checkpoint_for(ctx, fingerprint, result) if result.state == "done" and result.rc == 0 and not result.err else None
        except BaseException as exc:
            self._retire(slot)
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reason = str(exc) or type(exc).__name__
            return stream.fail(reason) if stream is not None else TurnResult(state="error", rc=1, err=reason)
        if result.state != "done" or result.rc != 0 or result.err:
            self._retire(slot)
            return result
        owned, should_retire = self._release(slot, epoch, fingerprint, checkpoint)
        if not owned:
            self._retire(slot)
            return stream.fail("aborted_or_evicted")
        if should_retire:
            self._finish_teardown(slot)
        return result

    def execute_if_eligible(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult | None:
        dec = classify_eligibility(ctx, self._driver, self._policy, check_frame=False)
        action: PoolAction = "fallback"
        frame = PoolFrame(dec.reason)
        try:
            if self._draining or not self._enabled:
                frame = PoolFrame("draining" if self._draining else "disabled")
            elif dec.key is not None:
                if is_cancelled(ctx):
                    frame = PoolFrame("cancelled")
                    return TurnResult(state="error", rc=1, err="cancelled")
                fingerprint = turn_fingerprint(ctx)
                slot, action, frame = self._acquire_slot(dec.key, ctx, fingerprint)
                if slot is not None:
                    return self._execute_on_slot(slot, ctx, frame.frame, sse_writer, fingerprint)
            return None
        finally:
            log_pool_decision(ctx, dec.affinity_src, action, frame.reason, delta_len=frame.delta_len, frame_bytes=len(frame.frame))
