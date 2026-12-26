"""Poll one turn's SQLite reasoning off the stdout thread and deliver FSM effects."""

from __future__ import annotations

import json
import os
import stat
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import accumulate, takewhile
from pathlib import Path
from sqlite3 import Connection
from threading import Event, Lock, Thread, current_thread
from typing import Final

from adapters import agy_sqlite_ro as ro
from adapters.agy_cid_binding import AgyCidBinder, BindRequest, BoundConversation
from core import agy_reasoning_flags as flags
from core import agy_reasoning_fsm as fsm
from core.agy_flag_config import select_agy_config_path, snapshot_read_limits
from core.agy_reasoning_proto import DEFAULT_MAX_STEP_BLOB_BYTES

_OPEN: Final = (fsm.FsmPhase.ARMED, fsm.FsmPhase.STREAMING, fsm.FsmPhase.DRAINING)
_FINAL_STATUS: Final = 3
_READ_MODE: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK  # A FIFO may hang.


# fmt: off
@dataclass(frozen=True, slots=True)
class RunnerConfig:
    active_poll_s: float = 0.1
    idle_poll_s: float = 0.5
    busy_timeout_ms: int = 30
    max_rows_per_tick: int = 16
    max_blob_bytes: int = DEFAULT_MAX_STEP_BLOB_BYTES
    max_tick_blobs_bytes: int = 262144
    join_timeout_s: float = 0.15
    final_drain_budget_s: float = 0.12
    breaker_failure_limit: int = 3
    fsm_config: fsm.FsmConfig = fsm.FsmConfig()

@dataclass(frozen=True, slots=True)
class RunnerMetrics:
    polls: int = 0
    rows_read: int = 0
    emitted_bytes: int = 0
    busy_count: int = 0
    error_count: int = 0
    breaker_state: str = "closed"
    drain_deadline_hits: int = 0
    active_conn: bool = False
    stopped: bool = False
    joined: bool = False
# fmt: on


def evaluate_sqlite_reasoning_policy(
    environ: Mapping[str, str] | None = None, *, config_path: Path | None = None
) -> flags.SqliteReasoningFlagDecision:
    """config_path is the default location. The AGY path variable overrides it."""
    env = os.environ if environ is None else environ
    snapshot, bad, limit = None, False, snapshot_read_limits(env)[1]
    try:
        path, _ = select_agy_config_path(environ, default_path=config_path)
        if path is not None:
            path = os.path.expanduser(path)
            with open(path, "rb", opener=lambda p, _: os.open(p, _READ_MODE)) as file:
                regular = stat.S_ISREG(os.fstat(file.fileno()).st_mode)
                raw = file.read(limit + 1) if regular else b""
            snapshot = json.loads(raw if len(raw) <= limit else b"")
    except (OSError, ValueError, RuntimeError):
        bad = True
    veto = env.get(flags.SQLITE_REASONING_ENV_KEY)
    return flags.resolve_sqlite_reasoning_flag(snapshot, veto, snapshot_corrupt=bad)


def _rows_within_budget(
    seen: tuple[ro.SqliteStepRow, ...], max_bytes: int
) -> list[ro.SqliteStepRow]:
    used = accumulate(0 if r.blob_oversized else r.raw_byte_len for r in seen)
    return [r for r, total in zip(seen, used) if total <= max_bytes]


class AgyReasoningRunner:
    """Serve one turn. After start() only the worker polls and delivers.

    Any thread may cancel, the turn owner makes all other calls. _wake doubles as
    the stop request. After stop_and_drain() returns True no callback can run."""

    def __init__(
        self,
        config: RunnerConfig,
        on_effects: Callable[[tuple[fsm.FsmEffect, ...]], None],
        binder: AgyCidBinder | None = None,
        policy_eval: Callable[[], flags.SqliteReasoningFlagDecision] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config, self._on_effects, self._clock = config, on_effects, clock
        self._binder = binder or AgyCidBinder()
        self._policy = policy_eval or evaluate_sqlite_reasoning_policy
        self._limit, self._fsm = config.breaker_failure_limit, config.fsm_config
        self._lock, self._conn_lock = Lock(), Lock()
        self._wake, self._sealed, self._drained = Event(), Event(), Event()
        self._counts: Counter[str] = Counter()
        self._state = fsm.ReasoningFsmState()
        self._active_conn: Connection | None = None
        self._request: BindRequest | None = None
        self._bound: BoundConversation | None = None
        self._thread: Thread | None = None
        self._deadline = float("inf")
        self._cursor = self._failures = 0

    def arm(self, request: BindRequest, *, initial_generation: int = 0) -> bool:
        """Bind once per runner. A refusal disables SQLite for the whole turn."""
        if self._request is not None or self._wake.is_set():
            return False
        self._request = request
        if self._policy().enabled:
            self._bound = self._binder.admit_and_bind(request).bound
        bound = self._bound
        self._step(fsm.InitializeTurn(bound is not None))
        if bound is not None:
            gen = max(bound.generation, initial_generation)
            self._step(fsm.BindAnchor(gen, bound.watermark, bound.provenance.value))
        return self._is_open()

    def begin_ack(self) -> None:
        self._step(fsm.BeginSyntheticAck())

    def complete_ack(self, generation: int, new_watermark: int) -> None:
        self._step(fsm.CompleteSyntheticAck(generation, new_watermark))

    def poll_once(self, now_s: float | None = None) -> float:
        """Read one snapshot and return the delay before the next tick."""
        cfg, state, bound = self._config, self._state, self._bound
        if bound is None or not self._is_open() or state.in_synthetic_ack:
            return cfg.idle_poll_s
        if not self._policy().enabled:
            self._deliver(self._step(fsm.DisableMidTurn()))
            return cfg.idle_poll_s
        floor = max(self._cursor, state.watermark)
        cap = min(cfg.max_blob_bytes, cfg.max_tick_blobs_bytes)
        snapshot = ro.read_sqlite_snapshot(
            bound.db_path,
            watermark=floor,
            config=ro.SqliteReadConfig(cfg.busy_timeout_ms, cfg.max_rows_per_tick, cap),
            conv_dir=bound.conv_dir,
            hooks=ro.SqliteReadHooks(self._read_cancelled, self._register),
        )
        rows = self._account(snapshot)
        steps = (fsm.StepDelta(r.idx, r.status, r.text, r.text_byte_len) for r in rows)
        now = self._clock() if now_s is None else now_s
        effects = self._step(fsm.ApplySnapshot(state.generation, tuple(steps), now))
        useful = self._deliver(effects) or self._cursor > floor
        return cfg.active_poll_s if useful else cfg.idle_poll_s

    def start(self) -> bool:
        ready = self._thread is None and not self._wake.is_set() and self._is_open()
        if ready:
            self._thread = Thread(target=self._run, daemon=True)
            self._thread.start()
        return ready

    def cancel(self, reason: str = "cancelled") -> None:
        self._seal(fsm.CancelOrDisconnect(reason))

    def stop_and_drain(self, *, allow_final_drain: bool = True) -> bool:
        """Release the CID lease only after the reader has provably exited."""
        thread = None if self._thread is current_thread() else self._thread
        if allow_final_drain and self._is_open() and not self._wake.is_set():
            self._final_drain(thread)
        self._seal(fsm.FinishFinalDrain())
        if thread is not None:
            thread.join(self._config.join_timeout_s)
        exited = self._thread is None or not self._thread.is_alive()
        if exited and self._bound is not None and self._request is not None:
            self._binder.release(self._bound.cid, self._request.turn_id)
            self._bound = None
        return exited

    def _final_drain(self, thread: Thread | None) -> None:
        budget = self._config.final_drain_budget_s
        self._step(fsm.BeginFinalDrain())
        self._deadline = self._clock() + budget
        self._wake.set()
        if thread is None:
            self._run()
        late = not self._drained.wait(budget) or self._clock() >= self._deadline
        self._counts.update(drain_deadline_hits=late)

    def metrics(self) -> RunnerMetrics:
        return RunnerMetrics(
            **self._counts,
            breaker_state="open" if self._failures >= self._limit else "closed",
            active_conn=self._active_conn is not None,
            stopped=self._wake.is_set(),
            joined=self._wake.is_set() and self._bound is None,
        )

    def _is_open(self) -> bool:
        return self._state.phase in _OPEN and self._failures < self._limit

    def _step(self, event: fsm.ReasoningEvent) -> tuple[fsm.FsmEffect, ...]:
        with self._lock:
            self._state, effects = fsm.step_reasoning_fsm(self._state, event, self._fsm)
        return effects

    def _account(self, snapshot: ro.SqliteSnapshot) -> list[ro.SqliteStepRow]:
        """Return the rows with text among those within the tick budget."""
        kinds, status, seen = ro.SqliteReadStatus, snapshot.status, snapshot.rows
        busy, cfg = status is kinds.BUSY, self._config
        error = status in (kinds.ERROR, kinds.INCOMPATIBLE, kinds.UNSAFE_PATH)
        self._failures = 0 if status is kinds.OK else self._failures + busy + error
        rows = _rows_within_budget(seen, cfg.max_tick_blobs_bytes)
        self._counts.update(polls=1, busy_count=busy, error_count=error)
        self._counts.update(rows_read=len(rows))
        # Finals may still grow, so re-read them until they hide newer steps.
        finals = [r.idx for r in takewhile(lambda r: r.status == _FINAL_STATUS, rows)]
        if finals and (
            snapshot.reason == "budget_deferred"
            or len(rows) < len(seen)
            or len(seen) >= cfg.max_rows_per_tick
        ):
            self._cursor = finals[-1] + 1
        return [r for r in rows if r.text]

    def _deliver(self, effects: tuple[fsm.FsmEffect, ...]) -> bool:
        if not effects or self._sealed.is_set():
            return False
        self._on_effects(effects)
        texts = [e.text for e in effects if isinstance(e, fsm.EmitReasoningDelta)]
        self._counts.update(emitted_bytes=len("".join(texts).encode()))
        return bool(texts)

    def _read_cancelled(self) -> bool:
        return self._sealed.is_set() or self._clock() >= self._deadline

    def _register(self, conn: Connection | None) -> None:
        with self._conn_lock:
            self._active_conn = conn

    def _seal(self, event: fsm.ReasoningEvent) -> None:
        self._sealed.set()
        self._wake.set()
        self._step(event)
        with self._conn_lock:
            if self._active_conn is not None:
                self._active_conn.interrupt()

    def _run(self) -> None:
        try:
            delay = 0.0
            while self._is_open() and not self._wake.wait(delay):
                delay = self.poll_once()
            if self._state.phase is fsm.FsmPhase.DRAINING:
                self.poll_once()
        finally:
            self._drained.set()
