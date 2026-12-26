"""One AGY attempt owns a CID, its SQLite reader and the stdout activity window."""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Lock, Thread

from adapters import agy_cid_binding as binding
from adapters.agy_config import AgyConfigSnapshot
from adapters.agy_late_reaper import DEFAULT_LATE_REAPER
from adapters.agy_reasoning_runner import (
    AgyReasoningRunner,
    evaluate_sqlite_reasoning_policy,
)
from adapters.agy_sqlite_ro import SqliteReadHooks, SqliteReadStatus
from adapters.agy_sqlite_ro import read_sqlite_max_idx
from adapters.agy_turn_resume import AgyLaunch, ResumeAttempt
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_reasoning_fsm import FsmConfig
from core.backend_adapter import BackendProtocolError, StreamSink, TurnContext
from core.stdio_resident.disconnect_guard import raise_client_disconnected

_log = logging.getLogger(__name__)


def _eligible_dir(ctx: TurnContext, launch: AgyLaunch) -> Path | None:
    iso, path = launch.iso, getattr(launch.snap, "dynamic_config_path", None)
    if not path or iso.is_zero_canon or getattr(ctx, "conversation_ephemeral", True):
        return None
    if not evaluate_sqlite_reasoning_policy(config_path=path).enabled:
        return None
    return binding.resolve_conversations_dir(iso.env, is_zero_canon=iso.is_zero_canon)


def _read_anchor(
    cid: str,
    directory: Path | None,
    config_path: Path | None = None,
    hooks: SqliteReadHooks = SqliteReadHooks(),
    deadline_s: float | None = None,
) -> int | None:
    if not directory or not cid:
        return None
    policy = evaluate_sqlite_reasoning_policy(config_path=config_path)
    # The standalone two-argument API has no turn configuration.
    standalone = config_path is None and deadline_s is None
    if not policy.enabled and not (
        standalone and policy.reason == "json_missing" and policy.env_permits
    ):
        return None
    result = read_sqlite_max_idx(
        directory / f"{cid}.db", conv_dir=directory, hooks=hooks, deadline_s=deadline_s
    )
    if result.status is SqliteReadStatus.OK and result.max_idx is not None:
        return result.max_idx + 1
    return None


def _preexisting(directory: Path, cid: str, spawn_wall_ns: int | None) -> bool:
    try:
        info = os.lstat(directory / f"{cid}.db")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    birth = getattr(info, "st_birthtime_ns", None)
    if not isinstance(birth, int):
        bt = getattr(info, "st_birthtime", None)
        if not isinstance(bt, (float, int)):
            return True
        # Round conservatively across the float timestamp's precision loss.
        birth = int(bt * 1_000_000_000) - 1024
    return spawn_wall_ns is None or birth <= spawn_wall_ns


class TurnRunner(AgyReasoningRunner):
    """Stop before the stream can wait on a stalled writer's lock."""

    timed_out = False
    _is_cancelled: Callable[[], bool] | None = None

    def _final_drain(self, thread: Thread | None) -> None:
        cfg = self._config
        deadline = time.monotonic() + cfg.join_timeout_s
        drain = min(cfg.final_drain_budget_s, cfg.join_timeout_s)
        self._config = replace(cfg, final_drain_budget_s=drain)
        super()._final_drain(thread)
        remaining = max(0.0, deadline - time.monotonic())
        self._config = replace(cfg, join_timeout_s=remaining)

    def _stop(self, allow_final_drain: bool) -> None:
        if self.timed_out or self.metrics().joined:
            return
        cfg = self._config
        try:
            if super().stop_and_drain(allow_final_drain=allow_final_drain):
                return
        finally:
            self._config = cfg
        self.timed_out = True
        self.cancel("join_timeout")
        _log.warning("agy_sqlite_join_timeout budget_s=%s", cfg.join_timeout_s)

    def stop_and_drain(self, *, allow_final_drain: bool = True) -> bool:
        self._stop(allow_final_drain)
        if not self.timed_out:
            return True
        if not allow_final_drain:
            if self._is_cancelled is not None and self._is_cancelled():
                raise_client_disconnected()
            return False
        raise BackendProtocolError("agy_sqlite_join_timeout")

    def join(self, late: list[TurnRunner]) -> None:
        self._stop(False)
        if self.timed_out:
            late.append(self)

    def reap(self) -> None:
        if self._thread is not None:
            self._thread.join()
        super().stop_and_drain(allow_final_drain=False)


def _hooks(runner: AgyReasoningRunner, ctx: TurnContext) -> SqliteReadHooks:
    def cancelled() -> bool:
        return runner._read_cancelled() or binding.is_cancelled(ctx)

    return SqliteReadHooks(is_cancelled=cancelled, register_conn=runner._register)


@contextmanager
def turn_resources() -> Iterator[tuple[ExitStack, list[TurnRunner]]]:
    """The isolation belongs to the whole turn, including any replay."""
    late: list[TurnRunner] = []
    with ExitStack() as home:
        try:
            yield home, late
        finally:
            if late:
                moved = home.pop_all()
                if not DEFAULT_LATE_REAPER.submit(late, moved.close):
                    for reader in late:
                        reader.reap()
                    moved.close()


class _Delivery:
    def __init__(
        self,
        attempt: ResumeAttempt,
        snap: AgyConfigSnapshot,
        writer: StreamSink | None,
        directory: Path | None,
        driver: AgyStreamJsonDriver | None = None,
    ) -> None:
        self.attempt, self.snap, self.directory = attempt, snap, directory
        self.driver = driver or AgyStreamJsonDriver(snap.resident)
        self.lock, self.deadline = Lock(), float("-inf")
        self.safety, self.idle = float("inf"), False
        self.runner: AgyReasoningRunner | None = None
        self.cid, self.post_ack_done = "", False
        self.spawn_wall_ns: int | None = None
        self._stdout_started = False
        self.clock: Callable[[], float] = time.monotonic
        path = getattr(snap, "dynamic_config_path", None)
        self.policy = partial(evaluate_sqlite_reasoning_policy, config_path=path)
        options = TurnStreamOptions(
            sqlite_lane=directory is not None,
            mark_emitted=attempt.mark_emitted,
            extend_deadline=self.extend,
            policy_eval=self.policy,
        )
        self.stream = AgyTurnStream(attempt.ctx, writer, options=options)

    def begin(self, clock: Callable[[], float]) -> None:
        with self.lock:
            if self.deadline == float("-inf"):
                self.clock, start = clock, clock()
                self.safety = start + self.snap.ext_max_timeout_s
            elif self.spawn_wall_ns is None or self._stdout_started or self.idle:
                return
            else:
                start = clock()
            # Start stdout's first-event window once, keeping the original safety cap.
            self._stdout_started = self.spawn_wall_ns is not None
            self.deadline = min(self.safety, start + self.snap.first_token_timeout_s)

    def extend(self, deadline: float) -> None:
        with self.lock:
            if self.idle:
                deadline = max(self.deadline, deadline)
            self.idle, self.deadline = True, min(self.safety, deadline)

    def wait_timeout(self) -> float:
        with self.lock:
            delay = self.deadline - self.clock()
            if self.runner and not self.idle:
                # A first SQLite delta can shorten the window during select.
                delay = min(delay, self.snap.ext_idle_timeout_s)
        ctx = self.attempt.ctx
        if self.runner and (ctx.cancel_event is not None or ctx.client_gone):
            if binding.is_cancelled(ctx):
                raise_client_disconnected()
            delay = min(delay, self.runner._config.active_poll_s)
        if delay <= 0:
            raise BackendProtocolError("agy_stream_timeout")
        return delay

    def fsm_config(self) -> FsmConfig:
        return FsmConfig(
            idle_timeout_s=self.snap.ext_idle_timeout_s,
            safety_cap_deadline_s=self.safety,
        )

    def _request(self, cid: str, anchor: int | None) -> binding.BindRequest:
        directory = self.directory
        assert directory is not None
        resumed = self.attempt.is_resume
        provenance = binding.CidProvenance
        source = (
            provenance.PRE_SPAWN_RESUME if resumed else provenance.NATIVE_CONTROL_FRAME
        )
        return binding.BindRequest(
            uuid.uuid4().hex,
            cid,
            source,
            directory,
            is_resumed=resumed,
            watermark=max(0, anchor or 0),
            preexisting_db_exists=not resumed
            and _preexisting(directory, cid, self.spawn_wall_ns),
        )

    def _arm(self, runner: AgyReasoningRunner, cid: str, floor: int | None) -> bool:
        self.begin(self.clock)
        if isinstance(runner, TurnRunner):
            runner._is_cancelled = partial(binding.is_cancelled, self.attempt.ctx)
        if not runner.arm(self._request(cid, floor)):
            return False
        self.cid = cid
        if not self.attempt.is_resume:
            return True
        # arm invokes attempt.note_post_ack_anchor under the provider's CID lease.
        anchor = self.attempt.anchor_idx
        if anchor is None:
            return self._advance("resume_anchor_failed", 1)
        runner.begin_ack()
        runner.complete_ack(1, anchor)
        return True

    def bind(self, cid: str, anchor: int | None, synthetic: int) -> None:
        runner = self.runner
        if not runner or not self.directory:
            return
        if self.post_ack_done and synthetic:
            return runner.cancel("late_cid_after_ack")
        if not self._arm(runner, cid, anchor):
            return
        if synthetic:
            runner.begin_ack()
            return
        self.stream.attach_runner(runner)
        if not self.attempt.is_resume:
            runner.start()

    def _advance(self, reason: str, generation: int) -> bool:
        runner = self.runner
        assert runner is not None
        # Reuse the FSM barrier to advance a reserved CID before polling.
        if generation == 1:
            runner.begin_ack()
        hooks = _hooks(runner, self.attempt.ctx)
        # SQLite uses the system monotonic clock even with an injected clock.
        deadline = time.monotonic() + (self.deadline - self.clock())
        anchor = _read_anchor(
            self.cid, self.directory, self.snap.dynamic_config_path, hooks, deadline
        )
        if anchor is None or anchor < 0 or (self.post_ack_done and anchor == 0):
            self.cid, self.attempt.anchor_idx = "", None
            runner.cancel(reason)
            runner.stop_and_drain(allow_final_drain=False)
            return False
        self.attempt.note_post_ack_anchor(anchor)
        runner.complete_ack(generation, anchor)
        return True

    def post_ack(self) -> None:
        self.post_ack_done = True
        if self.runner and self.cid and self._advance("ack_anchor_failed", 2):
            self.stream.attach_runner(self.runner)
