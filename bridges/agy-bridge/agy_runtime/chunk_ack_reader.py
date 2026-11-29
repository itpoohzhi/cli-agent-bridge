"""Bounded stdout reader draining Phase A ACK lines with a sliding idle window (BND-002)."""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any

from core.lossless_ack_policy import AckWaitPlan, compute_phase_deadline
from core.lossless_delivery_policy import (
    CancelFlag,
    ChunkDeliveryOptions,
    parse_ack_event,
)
from core.lossless_fsm import EventKind, SessionEvent

_ACK_LOG = {"timeout": "chunk_ack_timeout", "eof": "chunk_ack_eof"}


def _is_cancelled(cancel: CancelFlag | None) -> bool:
    res = cancel.is_set() if cancel else False
    return res


def io_err(epoch: int, seq: int, reason: str) -> SessionEvent:
    return SessionEvent(EventKind.IO_ERROR, epoch=epoch, seq=seq, reason=reason)


def cancel_ev(epoch: int, seq: int) -> SessionEvent:
    reason = "client_cancelled"
    return SessionEvent(EventKind.CANCEL, epoch=epoch, seq=seq, reason=reason)


def ack_outcome(
    status: str, ack_epoch: int | None, *, epoch: int, idx: int
) -> tuple[SessionEvent, str | None]:
    """Map a Phase A wait status to the FSM event and optional log event name."""
    if status == "ack" and isinstance(ack_epoch, int) and ack_epoch != epoch:
        return SessionEvent(
            EventKind.EPOCH_MISMATCH, epoch=ack_epoch, seq=idx, reason="epoch_mismatch"
        ), None
    if status == "ack":
        return SessionEvent(
            EventKind.ACK_OK, epoch=epoch, seq=idx, is_synthetic=True
        ), None
    if status == "cancelled":
        return cancel_ev(epoch, idx), None
    return io_err(epoch, idx, f"chunk_ack_{status}"), _ACK_LOG.get(status)


class _AckReader:
    """Bounded stdout reader draining exactly K = N - 1 Phase A ACK lines."""

    def __init__(
        self,
        stdout: IO[bytes] | None,
        expected_acks: int,
        *,
        clock_fn: Callable[[], float] | None = None,
        queue_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._stdout = stdout
        self._expected_acks = expected_acks
        self._clock: Callable[[], float] = clock_fn or time.monotonic
        self._queue: Any = (queue_factory or queue.Queue)()
        self._thread: threading.Thread | None = None
        self.last_plan: AckWaitPlan | None = None
        self.had_progress: bool = False
        self.sliding_resets: int = 0
        if expected_acks > 0:
            self._thread = threading.Thread(
                target=self._pump, name="agy-chunk-ack", daemon=True
            )
            self._thread.start()

    def now(self) -> float:
        return self._clock()

    def _pump(self) -> None:
        acks, stdout = 0, self._stdout
        try:
            while stdout is not None and acks < self._expected_acks:
                raw = stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                self._queue.put(line)
                acks += int(parse_ack_event(line)[0])
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(None)

    def _pop_line(
        self, deadline: float, cancel: CancelFlag | None
    ) -> tuple[str, str | None]:
        res: tuple[str, str | None] = ("timeout", None)
        while (rem := deadline - self._clock()) > 0:
            if _is_cancelled(cancel):
                res = ("cancelled", None)
                break
            try:
                line = self._queue.get(timeout=min(0.05, rem))
            except queue.Empty:
                continue
            if line is None:
                res = ("eof", None)
                break
            if line:
                res = ("line", line)
                break
        return res

    def _note_progress(self, plan: AckWaitPlan, line: str) -> AckWaitPlan:
        prev_resets = plan.sliding_resets
        plan = plan.on_progress(self._clock(), line)
        self.last_plan = plan
        self.had_progress = self.had_progress or plan.had_progress
        self.sliding_resets += plan.sliding_resets - prev_resets
        return plan

    def wait_ack(
        self,
        collected: list[str],
        options: ChunkDeliveryOptions,
        *,
        expected_chunk_index: int | None = None,
        expected_nonce: str | None = None,
        wait_plan: AckWaitPlan | None = None,
    ) -> tuple[str, int | None]:
        """Wait for one ACK line while buffering lines, notifying on_line and sliding on progress."""
        hooks = options.hooks
        cancel, on_line = (hooks.cancel_event, hooks.on_line) if hooks else (None, None)
        window = options.chunk_ack_timeout_s
        plan = wait_plan or AckWaitPlan.start(
            now=self._clock(),
            idle_window_s=window,
            phase_deadline=self._clock() + window,
            sliding_enabled=True,
        )
        res: tuple[str, int | None] = ("timeout", None)
        while True:
            status, line = self._pop_line(plan.current_deadline(), cancel)
            if line is None:
                self.last_plan = plan
                res = (status, None)
                break
            collected.append(line)
            if on_line:
                on_line(line)
            is_ack, ev_epoch = parse_ack_event(
                line,
                expected_chunk_index=expected_chunk_index,
                expected_nonce=expected_nonce,
            )
            if is_ack:
                self.last_plan = plan
                res = ("ack", ev_epoch)
                break
            plan = self._note_progress(plan, line)
        return res

    def join(self, timeout_s: float) -> bool:
        """Join the ACK reader thread up to timeout_s and report completion."""
        alive = False
        if self._thread:
            self._thread.join(timeout=timeout_s)
            alive = self._thread.is_alive()
        return not alive


def open_ack_reader(
    stdout: IO[bytes] | None,
    expected_acks: int,
    *,
    clock_fn: Callable[[], float],
    queue_factory: Callable[[], Any],
) -> _AckReader | None:
    """Start a Phase A reader for K = N - 1 ACKs, or None when K == 0."""
    if not expected_acks:
        return None
    return _AckReader(
        stdout, expected_acks, clock_fn=clock_fn, queue_factory=queue_factory
    )


@dataclass(frozen=True, slots=True)
class FrameWaitSpec:
    """Per-frame Phase A wait parameters."""

    chunk_index: int
    nonce: str | None
    phase_deadline: float
    sliding_enabled: bool


def wait_synthetic_ack(
    reader: _AckReader,
    collected: list[str],
    options: ChunkDeliveryOptions,
    spec: FrameWaitSpec,
) -> tuple[str, int | None]:
    """Wait for the Phase A ACK of one synthetic chunk with a sliding idle window."""
    plan = AckWaitPlan.start(
        now=reader.now(),
        idle_window_s=options.chunk_ack_timeout_s,
        phase_deadline=spec.phase_deadline,
        sliding_enabled=spec.sliding_enabled,
    )
    return reader.wait_ack(
        collected,
        options,
        expected_chunk_index=spec.chunk_index,
        expected_nonce=spec.nonce,
        wait_plan=plan,
    )


def reader_telemetry(reader: _AckReader | None) -> tuple[bool, int]:
    """Return (had_progress, sliding_resets) for a possibly absent reader."""
    return (reader.had_progress, reader.sliding_resets) if reader else (False, 0)


def write_ndjson_frame(stdin: IO[bytes] | None, ndjson: bytes) -> str | None:
    """Write and flush one NDJSON frame; return a failure reason or None."""
    if not stdin:
        return "stdin_unavailable"
    try:
        stdin.write(ndjson)
        stdin.flush()
    except (BrokenPipeError, OSError, ValueError):
        return "stdin_write_failed"
    return None


def close_stdin(proc: subprocess.Popen[bytes]) -> None:
    """Close proc.stdin, ignoring already-closed pipes."""
    if proc.stdin:
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass


def phase_a_deadline(
    clock_fn: Callable[[], float],
    n_chunks: int,
    options: ChunkDeliveryOptions,
    kill_grace_s: float,
) -> float:
    """Compute the absolute Phase A deadline for n_chunks frames."""
    return compute_phase_deadline(
        phase_start=clock_fn(),
        n_chunks=n_chunks,
        idle_window_s=options.chunk_ack_timeout_s,
        kill_grace_s=kill_grace_s,
    )
