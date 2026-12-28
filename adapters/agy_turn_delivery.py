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
from adapters.agy_join_resilience import (
    DEFAULT_QUARANTINE_REGISTRY,
    JoinDisposition,
    classify_unjoined_reader,
    handoff_late_readers,
)
from adapters.agy_late_reaper import DEFAULT_LATE_REAPER
from adapters.agy_reasoning_runner import (
    AgyReasoningRunner,
    evaluate_sqlite_reasoning_policy,
)
from adapters.agy_sqlite_ro import (
    SqliteReadHooks, SqliteReadStatus, read_sqlite_max_idx,
)
from adapters.agy_turn_resume import AgyLaunch, ResumeAttempt
from adapters.agy_turn_stream import AgyTurnStream, TurnStreamOptions
from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_reasoning_fsm import FsmConfig
from core.agy_turn_policy import AgyTurnPolicy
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


def _read_anchor(cid: str, directory: Path | None, config_path: Path | None = None,
                 hooks: SqliteReadHooks = SqliteReadHooks(),
                 deadline_s: float | None = None) -> int | None:
    if not directory or not cid:
        return None
    policy = evaluate_sqlite_reasoning_policy(config_path=config_path)
    standalone = config_path is None and deadline_s is None
    if not policy.enabled and not (
        standalone and policy.reason == "json_missing" and policy.env_permits
    ):
        return None
    result = read_sqlite_max_idx(directory / f"{cid}.db", conv_dir=directory,
                                 hooks=hooks, deadline_s=deadline_s)
    if result.status is SqliteReadStatus.OK and result.max_idx is not None:
        return result.max_idx + 1
    return None


def _preexisting(directory: Path, cid: str, spawn_wall_ns: int | None) -> bool:
    try:
        info = os.lstat(directory / f"{cid}.db")
    except OSError as exc:
        return not isinstance(exc, FileNotFoundError)
    birth = getattr(info, "st_birthtime_ns", None)
    if not isinstance(birth, int):
        bt = getattr(info, "st_birthtime", None)
        if not isinstance(bt, float | int):
            return True
        birth = int(bt * 1_000_000_000) - 1024
    return spawn_wall_ns is None or birth <= spawn_wall_ns


class TurnRunner(AgyReasoningRunner):
    timed_out = False
    _is_cancelled: Callable[[], bool] | None = None
    _disposition: JoinDisposition = JoinDisposition.OPEN

    def _client_cancelled(self) -> bool:
        return self._is_cancelled is not None and self._is_cancelled()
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
                self._disposition = JoinDisposition.JOINED
                return
        finally:
            self._config = cfg
        disp = classify_unjoined_reader(
            sink_in_flight=self.sink_in_flight, cancelled=self._client_cancelled()
        )
        self._disposition = disp
        if allow_final_drain and disp is JoinDisposition.DEFERRED_READER:
            self.interrupt_active_conn()
            _log.warning("agy_sqlite_join_deferred budget_s=%s", cfg.join_timeout_s)
            return
        self.timed_out = True
        self.cancel("join_timeout")
        _log.warning("agy_sqlite_join_timeout budget_s=%s", cfg.join_timeout_s)
    def _stop_result(self, allow_final_drain: bool) -> bool:
        if self._client_cancelled():
            raise_client_disconnected()
        if self.timed_out and allow_final_drain:
            raise BackendProtocolError("agy_sqlite_join_timeout")
        deferred = self._disposition is JoinDisposition.DEFERRED_READER
        return not (self.timed_out or deferred)
    def stop_and_drain(self, *, allow_final_drain: bool = True) -> bool:
        if self.timed_out:
            return self._stop_result(allow_final_drain)
        deferred = self._disposition is JoinDisposition.DEFERRED_READER
        if not allow_final_drain and deferred:
            if self._client_cancelled():
                raise_client_disconnected()
            return not self.is_reader_alive() and self.finalize_exited()
        if allow_final_drain and self._client_cancelled():
            self._stop(False)
            raise_client_disconnected()
        self._stop(allow_final_drain)
        return self._stop_result(allow_final_drain)
    def join(self, late: list[TurnRunner]) -> None:
        if self._disposition is not JoinDisposition.DEFERRED_READER:
            self._stop(False)
        elif not self.is_reader_alive():
            _ = self.finalize_exited()
        if not self.is_finalized:
            late.append(self)
    def reap(self) -> None:
        _ = DEFAULT_QUARANTINE_REGISTRY.reap_bounded(
            self, wait_s=self._config.idle_poll_s,
            max_watchers=DEFAULT_LATE_REAPER._max_pending,
        )


def _hooks(runner: AgyReasoningRunner, ctx: TurnContext) -> SqliteReadHooks:
    return SqliteReadHooks(
        is_cancelled=lambda: runner._read_cancelled() or binding.is_cancelled(ctx),
        register_conn=runner._register,
    )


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
                _ = handoff_late_readers(
                    late, moved.close, submit=DEFAULT_LATE_REAPER.submit,
                    max_watchers=DEFAULT_LATE_REAPER._max_pending,
                )


class _Delivery:
    def __init__(self, attempt: ResumeAttempt, snap: AgyConfigSnapshot,
                 writer: StreamSink | None, directory: Path | None,
                 driver: AgyStreamJsonDriver | None = None, *,
                 turn_policy: AgyTurnPolicy | None = None) -> None:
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
            sqlite_lane=directory is not None, mark_emitted=attempt.mark_emitted,
            extend_deadline=self.extend, policy_eval=self.policy,
            turn_policy=turn_policy,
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
        return FsmConfig(idle_timeout_s=self.snap.ext_idle_timeout_s,
                         safety_cap_deadline_s=self.safety)
    def _request(self, cid: str, anchor: int | None) -> binding.BindRequest:
        directory = self.directory
        assert directory is not None
        resumed, src = self.attempt.is_resume, binding.CidProvenance
        return binding.BindRequest(
            uuid.uuid4().hex, cid,
            src.PRE_SPAWN_RESUME if resumed else src.NATIVE_CONTROL_FRAME, directory,
            is_resumed=resumed, watermark=max(0, anchor or 0),
            preexisting_db_exists=not resumed
            and _preexisting(directory, cid, self.spawn_wall_ns),
        )
    def _arm(self, runner: AgyReasoningRunner, cid: str, floor: int | None) -> bool:
        self.begin(self.clock)
        if isinstance(runner, TurnRunner):
            runner._is_cancelled = partial(binding.is_cancelled, self.attempt.ctx)
            runner._on_thread_exit = partial(
                DEFAULT_QUARANTINE_REGISTRY.notify_exit,
                poll_s=runner._config.active_poll_s,
            )
            _ = DEFAULT_QUARANTINE_REGISTRY.await_cid_release(
                cid, timeout_s=runner._config.join_timeout_s
            )
        if not runner.arm(self._request(cid, floor)):
            return False
        self.cid = cid
        if self.attempt.is_resume:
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
        if generation == 1:
            runner.begin_ack()
        deadline = time.monotonic() + (self.deadline - self.clock())
        anchor = _read_anchor(self.cid, self.directory, self.snap.dynamic_config_path,
                              _hooks(runner, self.attempt.ctx), deadline)
        if anchor is None or anchor < 0 or (self.post_ack_done and anchor == 0):
            self.cid, self.attempt.anchor_idx = "", None
            runner.cancel(reason)
            _ = runner.stop_and_drain(allow_final_drain=False)
            return False
        self.attempt.note_post_ack_anchor(anchor)
        runner.complete_ack(generation, anchor)
        return True
    def post_ack(self) -> None:
        self.post_ack_done = True
        if self.runner and self.cid and self._advance("ack_anchor_failed", 2):
            self.stream.attach_runner(self.runner)
