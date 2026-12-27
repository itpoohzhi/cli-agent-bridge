"""Безопасное завершение резидентных agy-слотов и отложенное удаление HOME."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Lock, RLock, Thread
from typing import Protocol

from adapters.agy_join_resilience import DEFAULT_QUARANTINE_REGISTRY, ReapableReader, handoff_late_readers
from adapters.agy_late_reaper import DEFAULT_LATE_REAPER
from adapters.stdio_drivers.agy_stream_transport import WorkerTransport
from core.agy_resident_home import PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore, SlotEvent, SlotState, transition_slot
from core.backend_adapter import TurnContext

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TeardownProof:
    ownership_ok: bool
    emit_lock_acquired: bool
    pgid_exited: bool
    readers_finalized: bool

    @property
    def can_remove_home(self) -> bool:
        return self.ownership_ok and self.emit_lock_acquired and self.pgid_exited and self.readers_finalized


@dataclass(frozen=True, slots=True)
class ReapTarget:
    pgid: int
    home_dir: Path
    emit_lock: Lock
    terminate_group: Callable[[float], bool]
    readers: tuple[ReapableReader, ...]
    home_store: ResidentHomeStore
    reap_timeout_s: float
    on_complete: Callable[[bool], None]
    readers_fn: Callable[[], tuple[ReapableReader, ...]] | None = None


def env_digest(fwd_env: Mapping[str, str] | None) -> str:
    items = sorted((fwd_env or {}).items())
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def xdg_env(home_dir: Path) -> dict[str, str]:
    return {
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(home_dir / ".config"),
        "XDG_DATA_HOME": str(home_dir / ".local/share"),
        "XDG_STATE_HOME": str(home_dir / ".local/state"),
        "XDG_CACHE_HOME": str(home_dir / ".cache"),
    }


def _safe_remove_home(store: ResidentHomeStore, home_dir: Path) -> None:
    try:
        store.remove_slot_home(home_dir)
    except (ResidentHomeError, OSError):
        _LOG.warning("resident_home_remove_failed")


def _cleanup_once(target: ReapTarget, readers: tuple[ReapableReader, ...]) -> Callable[[], None]:
    mutex = Lock()
    completed = False

    def _deferred_cleanup() -> None:
        nonlocal completed
        with mutex:
            if completed or not all(r.is_finalized for r in readers):
                return
            completed = True
        _safe_remove_home(target.home_store, target.home_dir)
        target.on_complete(True)

    return _deferred_cleanup


class _LateReapAdapter:
    def __init__(self, reader: ReapableReader, wait_s: float, max_watchers: int) -> None:
        self._reader = reader
        self._wait_s = wait_s
        self._max_watchers = max_watchers

    def reap(self) -> None:
        _ = DEFAULT_QUARANTINE_REGISTRY.reap_bounded(
            self._reader, wait_s=self._wait_s, max_watchers=self._max_watchers,
        )


def reap_slot(target: ReapTarget, *, ownership_ok: bool = True, max_watchers: int | None = None) -> TeardownProof:
    if not ownership_ok:
        return TeardownProof(False, False, False, False)
    locked = target.emit_lock.acquire(timeout=min(0.25, target.reap_timeout_s))
    if not locked:
        _LOG.warning("resident_teardown_lock_busy pgid=%s", target.pgid)
        finalized = target.readers_fn is None and all(r.is_finalized for r in target.readers)
        return TeardownProof(True, False, False, finalized)
    try:
        readers = target.readers_fn() if target.readers_fn is not None else target.readers
        for reader in readers:
            if not reader.is_finalized:
                reader.interrupt_active_conn()
        dead = target.terminate_group(target.reap_timeout_s)
        if not dead:
            _LOG.warning("resident_pgid_not_confirmed_dead pgid=%s", target.pgid)
            return TeardownProof(True, True, False, all(r.is_finalized for r in readers))
        for reader in readers:
            if not reader.is_finalized and not reader.is_reader_alive():
                reader.finalize_exited()
        unfinalized = tuple(r for r in readers if not r.is_finalized)
        if not unfinalized:
            _safe_remove_home(target.home_store, target.home_dir)
            target.on_complete(True)
            return TeardownProof(True, True, True, True)
        mw = DEFAULT_LATE_REAPER._max_pending if max_watchers is None else max_watchers
        wait_s = max(0.05, min(0.5, target.reap_timeout_s))

        def _submit(batch: Sequence[ReapableReader], cb: Callable[[], None]) -> bool:
            wrapped = tuple(_LateReapAdapter(r, wait_s, mw) for r in batch)
            return DEFAULT_LATE_REAPER.submit(wrapped, cb)

        handoff_late_readers(unfinalized, _cleanup_once(target, readers), submit=_submit, max_watchers=mw)
        return TeardownProof(True, True, True, all(r.is_finalized for r in readers))
    finally:
        target.emit_lock.release()


class _SlotProto(Protocol):
    key: ResidentAffinityKey
    generation: int
    epoch: int
    state: SlotState
    transport: WorkerTransport
    spawn_cwd: str
    spawn_env_digest: str
    turns: int
    created_at: float
    last_used_at: float
    retired: bool
    teardown_started: bool
    reap_released: bool


class PoolLifecycle[_Slot: _SlotProto](ABC):
    """Владение слотами, резервирование reap и синхронизация остановки пула."""

    def __init__(self, policy: PoolPolicy) -> None:
        self._policy = policy
        self._lock = RLock()
        self._slots: dict[str, _Slot] = {}
        self._reap_cond = Condition(self._lock)
        self._reaping_count = self._drain_gen = 0
        self._gen_seq = self._epoch_seq = 0
        self._draining, self._enabled = False, True
        self._deferred_reap: list[_Slot] = []
        self._reap_retry_thread: Thread | None = None
        self._retry_until = float("inf")

    @abstractmethod
    def _finish_teardown(self, slot: _Slot) -> bool:
        """Завершить ранее захваченный teardown вне блокировки пула."""

    def schedule_deferred_reap(self, slot: _Slot) -> None:
        with self._lock:
            if not slot.teardown_started or slot.reap_released:
                return
            if all(pending is not slot for pending in self._deferred_reap):
                self._deferred_reap.append(slot)
            self._start_reap_retry()

    def _start_reap_retry(self) -> None:
        if not self._deferred_reap or time.monotonic() >= self._retry_until:
            return
        if self._reap_retry_thread is None or not self._reap_retry_thread.is_alive():
            self._reap_retry_thread = Thread(target=self._run_deferred_reap, daemon=True)
            self._reap_retry_thread.start()

    def _run_deferred_reap(self) -> None:
        while True:
            with self._lock:
                if not self._deferred_reap:
                    self._reap_retry_thread = None
                    return
                batch, self._deferred_reap = self._deferred_reap, []
            for index, slot in enumerate(batch):
                with self._lock:
                    if time.monotonic() >= self._retry_until:
                        self._deferred_reap.extend(batch[index:])
                        self._reap_retry_thread = None
                        return
                    if slot.reap_released:
                        continue
                self._finish_teardown(slot)
            time.sleep(0.02)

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
        with self._lock:
            self._retry_until = time.monotonic() + max(0.05, self._policy.reap_timeout_s)
            while self._reaping_count > 0 and (rem := self._retry_until - time.monotonic()) > 0.0:
                self._start_reap_retry()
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
        key = slot.key.canonical_key()
        if slot.teardown_started or self._slots.get(key) is not slot:
            return False
        slot.teardown_started, slot.retired = True, True
        slot.state, _ = transition_slot(slot.state, SlotEvent.REAPED, slot.epoch, slot.epoch)
        self._slots.pop(key)
        self._reaping_count += 1
        return True

    def _retire(self, slot: _Slot) -> bool:
        with self._lock:
            claimed = self._claim_teardown(slot)
        return claimed and self._finish_teardown(slot)

    def _owns_slot(self, slot: _Slot, epoch: int) -> bool:
        with self._lock:
            return self._slots.get(slot.key.canonical_key()) is slot and slot.epoch == epoch and not slot.retired

    def _is_expired(self, slot: _Slot, now: float) -> bool:
        return slot.retired or not slot.transport.alive() or bool(self._policy.evaluate_eviction(
            turns=slot.turns, age_s=now - slot.created_at,
            idle_s=now - slot.last_used_at, rss_mb=slot.transport.rss_mb(),
        ))

    def _sweep_expired(self, now: float, skip_key: str) -> list[_Slot]:
        return [
            s for sk, s in list(self._slots.items()) if sk != skip_key and s.state is not SlotState.BUSY
            and self._is_expired(s, now) and self._claim_teardown(s)
        ]

    def _try_reuse_or_evict(self, ctx: TurnContext, slot_key: str, now: float) -> tuple[_Slot | None, list[_Slot], int]:
        victims = self._sweep_expired(now, slot_key)
        slot = self._slots.get(slot_key)
        if slot is None or slot.state is SlotState.BUSY:
            return None, victims, (-1 if slot is not None else self._gen_seq + 1)
        if slot.spawn_cwd != ctx.cwd or slot.spawn_env_digest != env_digest(ctx.fwd_env) or self._is_expired(slot, now):
            if self._claim_teardown(slot):
                victims.append(slot)
            return None, victims, slot.generation + 1
        self._epoch_seq += 1
        slot.state, _ = transition_slot(slot.state, SlotEvent.ACQUIRE, self._epoch_seq, self._epoch_seq)
        slot.epoch, slot.last_used_at = self._epoch_seq, now
        return slot, victims, slot.generation
