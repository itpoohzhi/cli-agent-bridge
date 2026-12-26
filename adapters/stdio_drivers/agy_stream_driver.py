"""Агент-агностичный резидентный пул agy поверх NDJSON stream-json (Волна W2)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import threading
import time

from adapters.stdio_drivers.agy_config import load_agy_resident_config
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from adapters.stdio_drivers.agy_stream_transport import (
    EligibilityDecision, NdjsonLineBuffer, StreamAcc, SubprocessWorkerTransport,
    TransportFactory, WorkerTransport, classify_eligibility, emit_chunk,
    error_result, is_cancelled, merge_usage,
)
from core.agy_resident_home import (
    PoolPolicy, ResidentAffinityKey, ResidentHomeError, ResidentHomeStore,
    SlotEvent, SlotState, compute_host_budget, read_free_memory_pct,
    read_host_total_mb, transition_slot,
)
from core.backend_adapter import StreamSink, TurnContext, TurnResult

__all__ = (
    "EligibilityDecision", "NdjsonLineBuffer", "PoolDeps", "ResidentAgyPool",
    "SubprocessWorkerTransport", "WorkerTransport", "classify_eligibility",
)

@dataclass(frozen=True, slots=True)
class PoolDeps:
    """Внешние зависимости ResidentAgyPool для DI в L1/L2 тестах."""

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
    turns: int = 0
    private_cid: str = ""
    retired: bool = False

class ResidentAgyPool:
    """Lazy резидентный пул с атомарным резервом 512 MiB и epoch-fenced отменой."""

    def __init__(
        self, launcher_path: str, home_store: ResidentHomeStore, *,
        policy: PoolPolicy | None = None, deps: PoolDeps | None = None,
    ) -> None:
        self._launcher_path, self._home_store = launcher_path, home_store
        self._policy = policy if policy is not None else PoolPolicy()
        self._deps = deps if deps is not None else PoolDeps()
        self._base_env = dict(self._deps.base_env)
        cfg = load_agy_resident_config(self._base_env)
        self._driver = self._deps.driver if self._deps.driver is not None else AgyStreamJsonDriver(cfg)
        self._lock, self._slots = threading.RLock(), dict[str, _Slot]()
        self._active_sink: dict[int, StreamSink | None] = {}
        self._gen_seq, self._epoch_seq, self._drain_gen, self._draining = 0, 0, 0, False

    def begin_drain(self) -> tuple[int, int]:
        with self._lock:
            self._draining, self._drain_gen = True, self._drain_gen + 1
            return self._drain_gen, self.active_count()

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._slots.values() if s.state is SlotState.BUSY)

    def shutdown(self) -> None:
        with self._lock:
            self._draining, items = True, list(self._slots.values())
            self._slots.clear()
        for slot in items:
            slot.retired = True
            self._reap_pair(slot.transport, slot.home_dir)

    def abort_turn(self, key: ResidentAffinityKey, epoch: int) -> bool:
        """Идемпотентный epoch-fenced abort с полной зачисткой PGID и HOME."""
        with self._lock:
            slot = self._slots.get(key.canonical_key())
            if slot is None or slot.retired:
                return False
            next_state, effects = transition_slot(slot.state, SlotEvent.ABORT, slot.epoch, epoch)
            if "NOOP_STALE_EPOCH" in effects:
                return False
            slot.state, slot.retired = next_state, True
            self._slots.pop(key.canonical_key(), None)
        self._reap_pair(slot.transport, slot.home_dir)
        return True

    def _reap_pair(self, transport: WorkerTransport, home_dir: Path) -> None:
        try:
            transport.terminate_group(self._policy.reap_timeout_s)
        finally:
            try:
                self._home_store.remove_slot_home(home_dir)
            except (ResidentHomeError, OSError):
                pass

    def _source_home(self) -> Path:
        if self._deps.source_home is not None:
            return self._deps.source_home
        raw = (
            self._base_env.get("AGY_REAL_HOME")
            or self._base_env.get("HOME")
            or os.environ.get("AGY_REAL_HOME")
            or str(Path.home())
        )
        return Path(raw).expanduser()

    def _create_slot(self, key: ResidentAffinityKey, ctx: TurnContext, gen: int) -> _Slot | None:
        try:
            home_dir = self._home_store.prepare_slot_home(key, gen, self._source_home())
        except (ResidentHomeError, OSError):
            return None
        opts: dict[str, object] = {"model": ctx.target_model or ctx.model, "effort": ctx.effort}
        argv = self._driver.build_argv([self._launcher_path], opts)
        env = self._driver.build_env({**self._base_env, **(ctx.fwd_env or {}), "HOME": str(home_dir)})
        factory = self._deps.transport_factory
        try:
            transport = factory(argv, env, ctx.cwd or None) if factory else SubprocessWorkerTransport(argv, env, ctx.cwd or None)
        except OSError:
            self._home_store.remove_slot_home(home_dir)
            return None
        now, self._epoch_seq = self._deps.clock(), self._epoch_seq + 1
        state, _ = transition_slot(SlotState.STARTING, SlotEvent.READY, self._epoch_seq, self._epoch_seq)
        state, _ = transition_slot(state, SlotEvent.ACQUIRE, self._epoch_seq, self._epoch_seq)
        return _Slot(key, gen, self._epoch_seq, state, transport, home_dir, now, now)

    def _try_reuse_or_evict(self, slot_key: str, now: float) -> tuple[_Slot | None, _Slot | None, int]:
        slot = self._slots.get(slot_key)
        if slot is None or slot.state is SlotState.BUSY:
            return None, None, (-1 if slot is not None else self._gen_seq + 1)
        expired = self._policy.evaluate_eviction(
            turns=slot.turns, age_s=now - slot.created_at,
            idle_s=now - slot.last_used_at, rss_mb=slot.transport.rss_mb(),
        )
        if slot.retired or not slot.transport.alive() or expired:
            slot.state, _ = transition_slot(slot.state, SlotEvent.EVICT, slot.epoch, slot.epoch)
            slot.retired = True
            self._slots.pop(slot_key, None)
            return None, slot, slot.generation + 1
        self._epoch_seq += 1
        slot.state, _ = transition_slot(slot.state, SlotEvent.ACQUIRE, self._epoch_seq, self._epoch_seq)
        slot.epoch, slot.last_used_at = self._epoch_seq, now
        return slot, None, slot.generation

    def _admit_new(self, key: ResidentAffinityKey, ctx: TurnContext, next_gen: int) -> _Slot | None:
        slot_key = key.canonical_key()
        with self._lock:
            if self._draining or slot_key in self._slots:
                return None
            budget = compute_host_budget(
                self._policy, self._deps.total_mem_fn(), self._deps.free_mem_fn(), len(self._slots),
            )
            if not budget.can_admit:
                return None
            self._gen_seq = max(self._gen_seq, next_gen)
            slot = self._create_slot(key, ctx, self._gen_seq)
            if slot is not None:
                self._slots[slot_key] = slot
            return slot

    def _acquire_slot(self, key: ResidentAffinityKey, ctx: TurnContext) -> _Slot | None:
        with self._lock:
            if self._draining:
                return None
            reused, evicted, next_gen = self._try_reuse_or_evict(key.canonical_key(), self._deps.clock())
            if reused is not None or next_gen < 0:
                return reused
        if evicted is not None:
            self._reap_pair(evicted.transport, evicted.home_dir)
        return self._admit_new(key, ctx, next_gen)

    def _consume_line(self, line: str, slot: _Slot, sink: StreamSink | None, acc: StreamAcc) -> bool:
        if not line.strip():
            return True
        chunk = self._driver.decode_line(line)
        if (cid := self._driver.extract_control_cid(line)):
            slot.private_cid = cid
        if chunk is not None:
            acc.usage, acc.err = merge_usage(chunk, acc.usage), (chunk.error or acc.err)
            if not emit_chunk(sink, chunk, acc):
                acc.err = "client_disconnected"
                return False
        if self._driver.is_terminal(line, chunk):
            acc.done = True
        return True

    def _feed_lines(self, lines: list[str], slot: _Slot, sink: StreamSink | None, acc: StreamAcc) -> bool:
        return all(self._consume_line(line, slot, sink, acc) and not acc.done for line in lines)

    def _run_stream(self, slot: _Slot, ctx: TurnContext, frame: bytes, acc: StreamAcc) -> None:
        buf, idle_s = NdjsonLineBuffer(), max(0.05, float(ctx.idle_timeout_s or self._policy.turn_idle_s))
        if ctx.register_pgid is not None:
            ctx.register_pgid(slot.transport.pgid)
        slot.transport.write_frame(frame)
        sink = self._active_sink.get(slot.epoch)
        for raw in slot.transport.iter_chunks(idle_s):
            if is_cancelled(ctx):
                acc.err = "cancelled"
                return
            if not self._feed_lines(buf.feed(raw), slot, sink, acc):
                return
            if ctx.on_activity is not None:
                ctx.on_activity("chunk")
        if not acc.done and (tail := buf.flush()):
            self._consume_line(tail, slot, sink, acc)

    def _retire(self, slot: _Slot) -> None:
        with self._lock:
            if self._slots.get(slot.key.canonical_key()) is slot and not slot.retired:
                slot.state, _ = transition_slot(slot.state, SlotEvent.REAPED, slot.epoch, slot.epoch)
                slot.retired = True
                self._slots.pop(slot.key.canonical_key(), None)
        self._reap_pair(slot.transport, slot.home_dir)

    def _release(self, slot: _Slot) -> None:
        with self._lock:
            if self._slots.get(slot.key.canonical_key()) is slot and not slot.retired:
                slot.turns += 1
                slot.last_used_at = self._deps.clock()
                slot.state, _ = transition_slot(slot.state, SlotEvent.TURN_DONE, slot.epoch, slot.epoch)

    def _execute_on_slot(self, slot: _Slot, ctx: TurnContext, frame: bytes, sse_writer: StreamSink | None) -> TurnResult | None:
        acc = StreamAcc()
        self._active_sink[slot.epoch] = sse_writer
        try:
            self._run_stream(slot, ctx, frame, acc)
        except (OSError, TimeoutError) as exc:
            self._retire(slot)
            return error_result(acc, str(exc)) if acc.emitted else None
        finally:
            self._active_sink.pop(slot.epoch, None)
        if acc.err or not acc.done:
            self._retire(slot)
            return error_result(acc, "incomplete") if acc.emitted else None
        self._release(slot)
        return TurnResult(
            state="done", rc=0, text="".join(acc.texts),
            reasoning="".join(acc.reasonings), usage=acc.usage, zero_canon_clean_home=False,
        )

    def execute_if_eligible(self, ctx: TurnContext, sse_writer: StreamSink | None) -> TurnResult | None:
        """Исполняет eligible-ход на резидентном слоте или возвращает None (legacy fallback)."""
        if self._draining:
            return None
        decision = classify_eligibility(ctx, self._driver, self._policy)
        if not decision.eligible or decision.key is None:
            return None
        if (slot := self._acquire_slot(decision.key, ctx)) is None:
            return None
        return self._execute_on_slot(slot, ctx, decision.frame, sse_writer)
