# fmt: off
"""Снимок нейтральных настроек, кооперативный replay и единственный писатель SSE."""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, fields, replace
from typing import Protocol, Self, cast, final, override
import core.route_health_policy as routes
import core.runtime_env as cfg
import core.stream_activity_policy as activity
import core.stream_resilience_policy as policy
from core.agy_flag_config import resolve_resilience_config_path
from core.passthrough_sliding_window import SlidingDeadline
from core.sse_terminal_contract import terminal_contract_enabled
from core.sse_tool_delta_split import effective_wire_limits
from core.v2_sse import SseEvent, SseFrameFsm, SseOutcome

Headers = Collection[tuple[str, str]]
_SSE_HEADERS = (("Content-Type", "text/event-stream"),)
class StreamSink(Protocol):
    def start(self, status: int, headers: list[tuple[str, str]]) -> object: ...
    def write(self, data: bytes) -> object: ...
class ReadyEvent(Protocol):
    def is_set(self) -> bool: ...
    def wait(self, timeout: float) -> object: ...
@dataclass(frozen=True)
class StreamResilienceConfig:
    idle_timeout_s: float = 300.0
    safety_cap_s: float = 3600.0
    heartbeat_interval_s: float = 12.0
    passthrough_read_timeout_s: float = 300.0
    midstream_retry_enabled: bool = False
    precommit_flush_enabled: bool = False
    passthrough_early_flush_enabled: bool = False
    tool_rollback_enabled: bool = False
    max_retries: int = 2
    retry_total_budget_s: float = 1020.0
    retry_reserve_s: float = 5.5
    retry_min_attempt_s: float = 5.0
    backoff_base_s: float = 1.5
    backoff_cap_s: float = 8.0
    backoff_jitter_ratio: float = 0.25
    first_event_timeout_s: float = 120.0
    precommit_flush_s: float = 15.0
    passthrough_flush_s: float = 20.0
    early_poll_interval_s: float = 0.25
    cross_hop_margin_s: float = 30.0
    ledger_max_entities: int = 512
    readonly_tools: frozenset[str] = frozenset()
    mutating_tools: frozenset[str] = policy.DEFAULT_MUTATING_TOOLS
    sliding_activity_window_enabled: bool = False
    sliding_idle_timeout_s: float = 300.0
    admission_contract_enabled: bool = False
    pre_output_budget_s: float = 0.0
    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, *, agy_scoped: bool = False) -> Self:
        env: Mapping[str, str] = os.environ if environ is None else environ
        snapshot, broken = _snapshot(env, agy_scoped=agy_scoped, explicit_env=environ is not None)
        out: dict[str, object] = {}
        reused = ("BRIDGE_IDLE_TIMEOUT_S", "BRIDGE_STREAM_SAFETY_CAP_S", "BRIDGE_SSE_HEARTBEAT_INTERVAL_S", "BRIDGE_PASSTHROUGH_READ_TIMEOUT_S")
        for i, field in enumerate(fields(cls)):
            name, default = field.name, cast(object, field.default)
            default = out["idle_timeout_s"] if name == "sliding_idle_timeout_s" else default
            key = dict(enumerate(reused)).get(i, f"BRIDGE_STREAM_{name.upper()}")
            raw = snapshot.get(name, snapshot.get(key, env.get(key)))
            if isinstance(default, bool):
                out[name] = all((not broken, cfg.env_bool({key: str(raw)}, (key,), False)))
            elif isinstance(default, frozenset):
                out[name] = policy.parse_tool_names(raw, cast(frozenset[str], default))
            else:
                out[name] = _number(key, name, cast(float, default), raw)
        inst = replace(cls(), **out)
        object.__setattr__(inst, "_env", environ)
        object.__setattr__(inst, "_agy_scoped", agy_scoped)
        return inst
    def flag_enabled(self, name: str) -> bool:
        saved = cast(Mapping[str, str] | None, getattr(self, "_env", None))
        env = os.environ if saved is None else saved
        agy_scoped = bool(getattr(self, "_agy_scoped", False))
        snapshot, broken = _snapshot(env, agy_scoped=agy_scoped, explicit_env=saved is not None)
        key = f"BRIDGE_STREAM_{name.upper()}"
        raw = snapshot.get(name, snapshot.get(key, env.get(key, str(cast(object, getattr(self, name))))))
        return all((not broken, cfg.env_bool({key: str(raw)}, (key,), False)))
def _snapshot(environ: Mapping[str, str], *, agy_scoped: bool = True, explicit_env: bool = False) -> tuple[Mapping[str, object], bool]:
    raw = resolve_resilience_config_path(environ, agy_scoped=agy_scoped) or ("" if explicit_env else resolve_resilience_config_path(os.environ, agy_scoped=agy_scoped) or ("" if agy_scoped else "~/.config/cli-agent-bridge/dynamic_config.json"))
    if not raw:
        return {}, False
    try:
        reader = cast(Callable[[str], policy.Record | None], cfg.read_config_snapshot)
        return next(filter(None, (reader(os.path.expanduser(raw)),)), dict[str, object]()), False
    except cfg.ConfigSnapshotError:
        return {}, True
SHARED_PASSTHROUGH_TIMEOUT_KEYS: tuple[tuple[str, str], ...] = (
    ("idle_timeout_s", "BRIDGE_IDLE_TIMEOUT_S"), ("safety_cap_s", "BRIDGE_STREAM_SAFETY_CAP_S"),
    ("heartbeat_interval_s", "BRIDGE_SSE_HEARTBEAT_INTERVAL_S"), ("passthrough_read_timeout_s", "BRIDGE_PASSTHROUGH_READ_TIMEOUT_S"),
)
def read_passthrough_timeout_overrides(environ: Mapping[str, str]) -> tuple[dict[str, str], bool]:
    """Читает 4 общих таймаута passthrough из кэшированного dynamic_config.json."""
    snap, broken = _snapshot(environ, agy_scoped=False, explicit_env=environ is not os.environ)
    if broken or not snap:
        return {}, broken
    overrides: dict[str, str] = {}
    for short_name, env_key in SHARED_PASSTHROUGH_TIMEOUT_KEYS:
        raw = snap.get(short_name) if snap.get(short_name) is not None else snap.get(env_key)
        if isinstance(raw, (int, float, str)) and not isinstance(raw, bool):
            overrides[env_key] = str(raw)
    return overrides, False
def _number(key: str, name: str, default: float, raw: object) -> float:
    zero: dict[str, bool] = dict.fromkeys(("max_retries retry_reserve_s backoff_base_s "
        + "backoff_cap_s backoff_jitter_ratio cross_hop_margin_s").split(), True)
    high = {"backoff_jitter_ratio": 1.0, "max_retries": 999}.get(name, 86400)
    spec = cfg.NumSpec( (key,), default, 0, high,
        integer=isinstance(default, int), low_open=not zero.get(name, False), )
    env = {} if not policy.is_present(raw) else {key: str(raw)}
    return cast(float, cfg.parse_number(env, spec))
def sleep_with_keepalive( delay_s: float, emit_keepalive: Callable[[], object],
    config: StreamResilienceConfig,
    controls: tuple[Callable[[], float], Callable[[float], object], Callable[[], bool]]
    | None = None, ) -> bool:
    clock, sleeper, cancelled = next(
        filter(None, (controls,)), (time.monotonic, time.sleep, lambda: False) )
    end, pulse = clock() + delay_s, clock()
    ok = True
    while all((not cancelled(), clock() < end)):
        if clock() >= pulse:
            if emit_keepalive() is False:
                ok = False
                break
            pulse = clock() + config.heartbeat_interval_s
        _ = sleeper(min(config.early_poll_interval_s, max(0.0, end - clock())))
    return all((ok, not cancelled()))
@final
class MidstreamReplayOrchestrator:
    def __init__( self, config: StreamResilienceConfig,
        window: SlidingDeadline | activity.SlidingActivityWindow | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], object] = time.sleep, ) -> None:
        self.config, self._window = config, window
        self.clock, self.sleeper = clock, sleeper
        self.start_s, self.buffer = clock(), policy.UncommittedTurnBuffer()
    def _admission(self):
        from core.stream_deadline_contract import AdmissionInput, admit_attempts
        c = self.config
        return admit_attempts(AdmissionInput(c.retry_total_budget_s, c.retry_reserve_s, c.backoff_cap_s, c.max_retries + 1, c.first_event_timeout_s, c.pre_output_budget_s))
    def attempt_budget_s(self, attempt_index: int, elapsed_s: float | None = None) -> float:
        c = self.config
        if c.flag_enabled("admission_contract_enabled") and c.flag_enabled("sliding_activity_window_enabled"):
            return self._admission().attempt_budget_s
        elapsed = elapsed_s if policy.is_present(elapsed_s) else self.clock() - self.start_s
        return activity.compute_sliding_attempt_budget_s(activity.SlidingBudgetInput(
            c.retry_total_budget_s, c.retry_reserve_s, elapsed,
            c.flag_enabled("sliding_activity_window_enabled"), c.max_retries + 1,
            attempt_index, c.first_event_timeout_s, c.backoff_cap_s, ))
    def arm_attempt(self, budget: float) -> activity.SlidingActivityWindow:
        c = self.config
        admission = c.flag_enabled("admission_contract_enabled") and c.flag_enabled("sliding_activity_window_enabled")
        window = activity.SlidingActivityWindow(self.clock(), min(c.first_event_timeout_s, budget) if admission else c.first_event_timeout_s,
            c.sliding_idle_timeout_s, c.safety_cap_s if admission else budget)
        self._window = window
        return window
    def deadline_s(self) -> float:
        window = self._window
        if isinstance(window, activity.SlidingActivityWindow):
            return window.current_deadline()
        return window.deadline_s if policy.is_present(window) else float("inf")
    def had_progress(self) -> bool:
        window = self._window
        if isinstance(window, activity.SlidingActivityWindow):
            return window.check_expired(self.clock()).had_progress
        return bool(window and window.state and window.state.saw_useful_chunk)
    def backoff_s(self, retry_index: int) -> float:
        c = self.config
        base = c.backoff_base_s * 2.0 ** min(max(0, retry_index), c.max_retries)
        return min(c.backoff_cap_s, base * random.uniform(1 - c.backoff_jitter_ratio, 1 + c.backoff_jitter_ratio))
    def record_upstream_activity(self, is_useful_chunk: bool) -> None:
        window = self._window
        if isinstance(window, SlidingDeadline):
            window.advance(self.clock(), is_useful_chunk)
        elif policy.is_present(window) and is_useful_chunk:
            _ = window.record_signal("content", "progress", self.clock())
    def run_with_resilience( self, run_attempt: Callable[[int, float], policy.Record],
        ledger: policy.MidstreamStepLedger, emit_keepalive: Callable[[], object],
        cancelled: Callable[[], bool] = lambda: False, ) -> policy.Record:
        c = self.config
        self.start_s = self.clock()
        result: policy.Record = {"state": "error", "err": "retry_budget_exhausted"}
        admission = c.flag_enabled("admission_contract_enabled")
        sliding = c.flag_enabled("sliding_activity_window_enabled") if admission else False
        if admission and not sliding:
            logging.getLogger(__name__).info("admission_contract_ignored reason=sliding_disabled")
        admitted_attempts = self._admission().admitted_attempts if admission and sliding else c.max_retries + 1
        for i in range(admitted_attempts):
            enabled = c.flag_enabled("midstream_retry_enabled")
            if any((cancelled(), all((i, not enabled)))):
                result = {"state": "cancelled"}
                break
            budget = self.attempt_budget_s(i) if enabled or (admission and sliding) else c.first_event_timeout_s
            if not budget:
                result = {"state": "error", "err": "retry_budget_exhausted"}
                break
            result = run_attempt(i, budget)
            status = result.get("status_code", 0)
            category = policy.normalize_stream_interruption(
                status if isinstance(status, int) else 0, str(result.get("err", "")))
            if not all( ( enabled, c.flag_enabled("midstream_retry_enabled"),
                    category == routes.FailureCategory.CAPACITY_EXHAUSTED,
                    i < admitted_attempts - 1,
                    policy.can_safely_replay_turn(ledger.snapshot(), ledger.last_committed_step_idx), ) ):
                break
            self.buffer.rollback_uncommitted()
            if not sleep_with_keepalive(self.backoff_s(i), emit_keepalive, c, (self.clock, self.sleeper, cancelled)):
                result = {"state": "cancelled"}
                break
        return result
def _error_sse(message: str, model: str) -> str:
    error = { "message": routes.redact_diagnostic_text(message), "type": "stream_error",
        "code": "stream_error", }
    chunk: dict[str, object] = { "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": None}], "error": error, }
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
class _SseWireFsm(SseFrameFsm):
    """Сохраняет исходные байты кадров; семантику и лимиты проверяет FSM."""

    def __init__(self, write: Callable[[bytes], bool]) -> None:
        limits = effective_wire_limits()
        self._wire_limit: int = limits.max_event_bytes
        super().__init__(limits)
        self._write: Callable[[bytes], bool] = write
        self._wire_pending: bytearray = bytearray()
        self._trailing_cr: bool = False
        self.write_failed: bool = False

    @override
    def _dispatch(self) -> SseEvent | None:
        event = super()._dispatch()
        self.write_failed = not self._write(bytes(self._wire_pending))
        self._wire_pending.clear()
        return event

    def _feed_wire_piece(self, piece: bytes) -> bool:
        if len(self._wire_pending) + len(piece) > self._wire_limit:
            self._outcome: SseOutcome = SseOutcome.SSE_LIMIT_EXCEEDED
        else:
            self._wire_pending.extend(piece)
            _ = self.feed(piece)
        if self.terminal or self.write_failed:
            self._wire_pending.clear()
            return False
        return True

    def feed_wire(self, data: bytes) -> bool:
        # CR в конце chunk удерживается до следующего байта, чтобы сохранить CRLF.
        if self._trailing_cr and data:
            self._trailing_cr = False
            crlf = data.startswith(b"\n")
            if not self._feed_wire_piece(b"\r\n" if crlf else b"\r"):
                return self.done and not self.write_failed
            if crlf:
                data = data[1:]
        if data.endswith(b"\r"):
            data, self._trailing_cr = data[:-1], True
        pos = 0
        for match in re.finditer(rb"\r\n|\r|\n", data):
            if not self._feed_wire_piece(data[pos:match.end()]):
                self._trailing_cr = False
                return self.done and not self.write_failed
            pos = match.end()
        if not self._feed_wire_piece(data[pos:]):
            self._trailing_cr = False
            return self.done and not self.write_failed
        if len(self._wire_pending) + self._trailing_cr > self._wire_limit:
            self._outcome = SseOutcome.SSE_LIMIT_EXCEEDED
            self._wire_pending.clear()
            self._trailing_cr = False
            return False
        return True

@final
class EarlyCommitSinkCoordinator:
    def __init__( self, sink: StreamSink, config: StreamResilienceConfig,
        clock: Callable[[], float] = time.monotonic,
        error_formatter: Callable[..., str] = _error_sse, ) -> None:
        self.sink, self.config = sink, config
        self.clock, self.error_formatter = clock, error_formatter
        self._sink_lock = threading.Lock()
        self.headers_committed = self.cancelled = self._closed = False
        self._terminal_sent = False
        self._frames = _SseWireFsm(self._write_locked)
    def _write_locked(self, data: bytes | None, status: int = 200,
                      headers: Headers = _SSE_HEADERS) -> bool:
        ok = False
        if not any((self.cancelled, self._closed)):
            try:
                if getattr(self.sink, "client_gone", False):
                    policy.raise_error(BrokenPipeError())
                if not self.headers_committed:
                    _ = self.sink.start(status, list(headers))
                    self.headers_committed = True
                ok = True
                if policy.is_present(data):
                    ok = self.sink.write(data) is not False
                    if not ok:
                        self.cancelled = self._closed = True
            except (OSError, ValueError):
                self.cancelled, self._closed = True, True
                ok = False
        return ok
    def emit_chunk(self, data: bytes) -> bool:
        if terminal_contract_enabled() and self.wire_limit_exceeded and data.startswith(b"event: error\n"):
            return self.emit_terminal_frame(data)
        with self._sink_lock:
            ok = False
            if not any((self.cancelled, self._closed)):
                ok = self._frames.feed_wire(data)
                self._closed = self._frames.terminal or not ok
                self.cancelled = self.cancelled or (not ok and (not terminal_contract_enabled() or not self.wire_limit_exceeded))
        return ok
    @property
    def wire_outcome(self) -> SseOutcome:
        return self._frames.outcome
    @property
    def wire_limit_exceeded(self) -> bool:
        return self.wire_outcome is SseOutcome.SSE_LIMIT_EXCEEDED
    def emit_terminal_frame(self, frame: bytes) -> bool:
        with self._sink_lock:
            if self.cancelled or self._terminal_sent or self._frames.done:
                return False
            self._terminal_sent = True
            self._closed = False
            try:
                return self._write_locked(frame)
            finally:
                self._closed = True
    def write_keepalive(self) -> bool:
        with self._sink_lock:
            return self._write_locked(b": keepalive\n\n")
    def await_headers_or_flush(self, ready: ReadyEvent, *, flush_after_s: float | None = None) -> None:
        threshold = flush_after_s if policy.is_present(flush_after_s) else self.config.precommit_flush_s
        start = pulse = self.clock()
        while not any((ready.is_set(), self.cancelled, self._closed)):
            if getattr(self.sink, "client_gone", False):
                self.cancel()
                break
            elapsed = self.clock() - start
            enabled = any((self.config.flag_enabled("precommit_flush_enabled"), self.config.flag_enabled("passthrough_early_flush_enabled")))
            flush = policy.should_flush_precommit_headers(elapsed, threshold, False)
            if all((enabled, flush, self.clock() >= pulse)):
                _ = self.write_keepalive()
                pulse = self.clock() + self.config.heartbeat_interval_s
            _ = ready.wait(self.config.early_poll_interval_s)
    def emit_error_and_done(self, message: str, *, model: str = "bridge-stream") -> None:
        with self._sink_lock:
            clean = routes.redact_diagnostic_text(message)
            _ = self._write_locked(self.error_formatter(clean, model=model).encode())
            self._closed = self._terminal_sent = True
    def cancel(self) -> None:
        with self._sink_lock:
            self.cancelled, self._closed = True, True
    cancel_on_disconnect = cancel
    write_chunk = emit_chunk
    def start_headers(self, status: int = 200, headers: Headers = _SSE_HEADERS) -> bool:
        with self._sink_lock:
            return self._write_locked(None, status, headers)
    def close(self) -> None:
        with self._sink_lock:
            self._closed = True
