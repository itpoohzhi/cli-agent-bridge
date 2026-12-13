"""Sync primitives, state wrapper, and metadata helpers for lossless delivery."""

from __future__ import annotations

import inspect
import logging
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, cast

from core.lossless_contracts import LosslessLimits, LossReceipt
from core.lossless_delivery_policy import MAX_FINAL_TURN_TOTAL_S, ChunkDeliveryOptions
from core.lossless_fsm import SessionEvent, SessionSnapshot, SessionState, step

from .chunk_delivery_adapter import ChunkDeliveryResult
from .process_admission_guard import ProcessAdmissionGuard

_STATUS_BY_STATE: Final[Mapping[SessionState, int]] = MappingProxyType(
    {
        SessionState.COMPLETED: 200,
        SessionState.REJECTED: 413,
        SessionState.CANCELLED: 499,
        SessionState.EPOCH_MISMATCH: 409,
    }
)
_RECEIPT_KEYS: Final[tuple[str, ...]] = tuple(
    "ok state chunks_delivered anchor_committed http_status reason".split()
)


def terminal_http_status(state: SessionState) -> int:
    """Map a terminal SessionState to its HTTP status code."""
    return _STATUS_BY_STATE.get(state, 400)


def resolve_log_fn(run: object) -> Callable[[str], None]:
    """Resolve callable _log on run, run's module, or fallback warning logger."""
    found = [
        cast(Callable[[str], None], fn)
        for owner in (run, sys.modules.get(type(run).__module__))
        if callable(fn := getattr(owner, "_log", None))
    ]
    log_fn = found[0] if found else logging.getLogger("agy_bridge.lossless").warning
    return log_fn


def run_request_id(run: object) -> str:
    """Return run.req_id or fallback pid=<pid>."""
    req_id = getattr(run, "req_id", None)
    res = str(req_id) if req_id else f"pid={os.getpid()}"
    return res


def summarize_receipt(receipt: LossReceipt | None) -> str:
    """Format allow-listed receipt metadata as key=value pairs."""
    summary = ""
    if receipt:
        raw: object = receipt
        pairs = (
            ((k, raw.get(k)) for k in _RECEIPT_KEYS)
            if isinstance(raw, Mapping)
            else ((k, getattr(raw, k, None)) for k in _RECEIPT_KEYS)
        )
        summary = " ".join(f"{k}={v}" for k, v in pairs if v is not None)
    return summary


def make_delivery_result(snap: SessionSnapshot, reason: str) -> ChunkDeliveryResult:
    """Build a ChunkDeliveryResult from a SessionSnapshot."""
    return ChunkDeliveryResult(
        ok=snap.state == SessionState.COMPLETED,
        state=snap.state,
        chunks_delivered=snap.acked_chunks,
        anchor_committed=snap.anchor_committed,
        stdout_lines=(),
        http_status=terminal_http_status(snap.state),
        reason=reason,
    )


class LosslessDeliveryChannel:
    """Thread-safe single-slot handoff and latest-snapshot owner for Phase A/B."""

    def __init__(self, initial_snap: SessionSnapshot | None = None) -> None:
        self._lock, self._done = threading.Lock(), threading.Event()
        self._latest_snap, self._timed_out = initial_snap, False
        self._result: ChunkDeliveryResult | None = None

    def record_snapshot(self, snap: SessionSnapshot | None) -> None:
        with self._lock:
            if not self._timed_out:
                self._latest_snap = snap

    def latest_snapshot(self) -> SessionSnapshot | None:
        with self._lock:
            return self._latest_snap

    def publish(
        self, res: ChunkDeliveryResult | None, run: object | None = None
    ) -> None:
        with self._lock:
            if not self._timed_out:
                self._result = res
                if run:
                    setattr(run, "_lossless_result", res)
                self._done.set()

    def mark_timed_out(self) -> SessionSnapshot | None:
        with self._lock:
            self._timed_out = True
            return self._latest_snap

    def wait(self, timeout_s: float) -> bool:
        return self._done.wait(timeout_s)

    def result(self) -> ChunkDeliveryResult | None:
        with self._lock:
            return self._result


MAX_INFLIGHT_LIVENESS_PROBES = 4
_PROBE_SLOTS = threading.BoundedSemaphore(MAX_INFLIGHT_LIVENESS_PROBES)

class _BoundedLivenessProbe:
    def __init__(self, probe_fn, stop_event):
        self._probe_fn, self._stop = probe_fn, stop_event
        self._lock, self._done = threading.Lock(), threading.Event()
        self._inflight = False
        self._latest: float | None = None
        self._has_result = False
        self._watermark: float | None = None
    @staticmethod
    def _valid_progress(val) -> float | None:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val)
        return None
    def kick(self) -> None:
        with self._lock:
            if self._inflight:
                return
            slots = _PROBE_SLOTS
            self._done.clear()
            if not slots.acquire(blocking=False):
                return
            self._inflight = True
            try:
                threading.Thread(target=self._collect, args=(slots,), daemon=True).start()
            except Exception:
                self._inflight = False
                slots.release()
    def _collect(self, slots) -> None:
        try:
            try:
                val = self._valid_progress(self._probe_fn())
            except Exception:
                val = None
            with self._lock:
                self._latest, self._has_result = val, True
        finally:
            with self._lock:
                self._inflight = False
                self._done.set()
            slots.release()

    def capture_baseline(self, budget_s: float) -> None:
        self.kick()
        self._done.wait(max(0.0, min(budget_s, 0.02)))
        with self._lock:
            if self._has_result and self._latest is not None:
                self._watermark = self._latest

    def check_advanced(self, budget_s: float) -> bool:
        if self._stop.is_set() or budget_s <= 0.0:
            return False
        self.kick()
        self._done.wait(budget_s)
        if self._stop.is_set() or not self._done.is_set():
            return False
        with self._lock:
            val = self._latest if self._has_result else None
            floor = 0.0 if self._watermark is None else self._watermark
            if val is None or val <= floor:
                return False
            self._watermark = val
            return True


class FinalTurnIdleWatchdog:
    """Sliding idle-window + absolute-cap watchdog firing on_timeout at most once."""

    def __init__(
        self,
        idle_timeout_s: float,
        on_timeout: Callable[..., object],
        *,
        clock: Callable[[], float] = time.monotonic,
        max_total_s: float = MAX_FINAL_TURN_TOTAL_S,
        liveness_probe: Callable[[], float | None] | None = None,
    ) -> None:
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._idle, self._cap = idle_timeout_s, max_total_s
        self._clock, self._on_timeout = clock, on_timeout
        self._start = self._last = clock()
        self._probe = _BoundedLivenessProbe(liveness_probe, self._stop) if liveness_probe else None
        self._fired, self._fire_count = False, 0
        self._thread: threading.Thread | None = None

    @property
    def fire_count(self) -> int:
        with self._lock:
            return self._fire_count

    def touch(self) -> None:
        with self._lock:
            self._last = self._clock()

    def start(self) -> None:
        if self._probe is not None:
            self._probe.capture_baseline(min(self._idle * 0.25, self._cap))
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._fired = True
            self._stop.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _claim_timeout(self, cap_deadline: float) -> float | None:
        with self._lock:
            if self._fired or self._stop.is_set():
                return None
            now = self._clock()
            if now < min(self._last + self._idle, cap_deadline):
                return None
            self._fired = True
            self._fire_count += 1
            return max(0.0, now - self._start)

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                if self._fired:
                    break
                now = self._clock()
                cap_deadline = self._start + self._cap
                rem = min(self._last + self._idle, cap_deadline) - now
            if rem > 0.0:
                self._stop.wait(rem)
                continue
            probe_budget = min(self._idle * 0.25, max(0.0, cap_deadline - now))
            if now < cap_deadline and self._probe is not None:
                if self._probe.check_advanced(probe_budget):
                    self.touch()
                    continue
            waited_s = self._claim_timeout(cap_deadline)
            if waited_s is None:
                continue
            p = inspect.signature(self._on_timeout).parameters
            self._on_timeout(waited_s) if p else self._on_timeout()
            break


class _FinalTurnState:
    """Lock-protected FSM state and result updater for the final turn."""

    def __init__(self, snap: SessionSnapshot, run: object) -> None:
        self._lock, self._snap, self._run = threading.Lock(), snap, run

    def snapshot(self) -> SessionSnapshot:
        with self._lock:
            return self._snap

    def transition(self, event: SessionEvent) -> tuple[bool, SessionSnapshot]:
        with self._lock:
            changed = not self._snap.is_terminal
            if changed:
                self._snap, _ = step(self._snap, event)
                res = make_delivery_result(self._snap, event.reason)
                setattr(self._run, "_lossless_result", res)
            return changed, self._snap


@dataclass(frozen=True, slots=True)
class FinalTurnContext:
    """Coordinated Phase A/B context passed into stream_final_turn."""

    channel: LosslessDeliveryChannel
    guard: ProcessAdmissionGuard
    limits: LosslessLimits
    options: ChunkDeliveryOptions
    n_chunks: int
