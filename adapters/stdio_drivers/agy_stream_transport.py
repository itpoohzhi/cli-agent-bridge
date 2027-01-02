"""Транспорт, NDJSON-буфер и стриминг-хелперы для резидентного пула agy."""

from __future__ import annotations

import codecs
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
import errno
import os
import select
import signal
import subprocess
import threading
import time
from typing import Protocol

from adapters.stdio_drivers.agy_pool_eligibility import EligibilityDecision, classify_eligibility
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.backend_routing_models import Usage
from core.stdio_resident.protocol_driver import DecodedChunk
from core.turn_usage import UsageScope

__all__ = ("EligibilityDecision", "NdjsonLineBuffer", "SubprocessWorkerTransport", "TransportFactory", "WorkerTransport", "classify_eligibility")

_POLL_TICK_S = 0.05
_DEFAULT_MAX_LINE_BYTES = 16 * 1024 * 1024
CancelFn = Callable[[], bool]

class WorkerTransport(Protocol):
    @property
    def pid(self) -> int: ...
    @property
    def pgid(self) -> int: ...
    def rss_mb(self) -> int: ...
    def alive(self) -> bool: ...
    def write_frame(self, frame: bytes, *, timeout_s: float = 10.0, cancel_fn: CancelFn | None = None) -> None: ...
    def iter_chunks(self, timeout_s: float, *, cancel_fn: CancelFn | None = None) -> Iterator[bytes]: ...
    def terminate_group(self, timeout_s: float) -> bool: ...
    def close(self) -> None: ...

TransportFactory = Callable[[list[str], Mapping[str, str], str | None], WorkerTransport]

@dataclass(slots=True)
class StreamAcc:
    texts: list[str] = field(default_factory=list)
    reasonings: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    emitted: bool = False
    done: bool = False
    err: str = ""

def pgid_alive(pgid: int) -> bool:
    try:
        if pgid <= 0:
            return False
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True

def _read_pgid_rss_kb(pid: int, pgid: int) -> int:
    for args in (["ps", "-o", "rss=", "-g", str(pgid)], ["ps", "-o", "rss=", "-p", str(pid)]):
        try:
            proc = subprocess.run(args, capture_output=True, text=True, check=False, timeout=2.0)
            if (vals := [int(t) for t in proc.stdout.split() if t.isdigit()]):
                return sum(vals)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return 0

def _read_chunk_retry(fd: int) -> bytes | None:
    try:
        return os.read(fd, 65536)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
            return None
        return b"" if exc.errno == errno.EBADF else (_ for _ in ()).throw(exc)

def _kill_pgid(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass

def _check_cancel(cancel_fn: CancelFn | None) -> bool:
    return bool(cancel_fn()) if cancel_fn is not None else False

class SubprocessWorkerTransport:
    """Транспорт PGID (DEVNULL stderr, nonblocking stdin/stdout, _io_lock вокруг select+read/write)."""

    def __init__(self, argv: list[str], env: Mapping[str, str], cwd: str | None = None) -> None:
        self._io_lock, self._closed = threading.RLock(), False
        self._init_latched, self._init_bytes = False, b""
        self._init_elapsed_ms: float | None = None
        self._prefetched_chunks: list[bytes] = []
        self._proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=dict(env), cwd=cwd or None, start_new_session=True, bufsize=0,
        )
        self._pgid = self._proc.pid
        try:
            self._pgid = os.getpgid(self._proc.pid)
            for pipe in (self._proc.stdin, self._proc.stdout):
                if pipe is not None:
                    os.set_blocking(pipe.fileno(), False)
        except BaseException:
            try:
                reaped = self.terminate_group(1.0)
            except BaseException:
                reaped = False
            if not reaped:
                raise RuntimeError(f"worker_init_reap_failed pgid={self._pgid}") from None
            raise

    @property
    def pid(self) -> int: return self._proc.pid
    @property
    def pgid(self) -> int: return self._pgid
    def alive(self) -> bool: return self._proc.poll() is None
    def rss_mb(self) -> int: return 0 if not self.alive() else _read_pgid_rss_kb(self._proc.pid, self._pgid) // 1024

    @staticmethod
    def _write_some(fd: int, chunk: memoryview) -> int:
        try:
            return os.write(fd, chunk)
        except BlockingIOError:
            return 0
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return 0
            raise

    def _write_step(self, view: memoryview, wait_s: float) -> int:
        with self._io_lock:
            if self._closed or self._proc.stdin is None:
                raise BrokenPipeError("worker stdin closed")
            fd = self._proc.stdin.fileno()
            try:
                ready = select.select([], [fd], [], wait_s)[1]
            except (OSError, ValueError) as exc:
                raise BrokenPipeError("worker stdin closed") from exc
            return self._write_some(fd, view) if ready else 0

    def write_frame(self, frame: bytes, *, timeout_s: float = 10.0, cancel_fn: CancelFn | None = None) -> None:
        view, sent, deadline = memoryview(frame), 0, time.monotonic() + max(0.05, timeout_s)
        while sent < len(view):
            if _check_cancel(cancel_fn):
                raise InterruptedError("cancelled")
            if (rem := deadline - time.monotonic()) <= 0.0:
                raise TimeoutError("worker stdin write timeout")
            sent += self._write_step(view[sent:], min(_POLL_TICK_S, rem))

    def _read_step(self, wait_s: float) -> bytes | None:
        with self._io_lock:
            if self._closed or self._proc.stdout is None:
                return b""
            fd = self._proc.stdout.fileno()
            try:
                ready = select.select([fd], [], [], wait_s)[0]
            except (OSError, ValueError):
                return b""
            return _read_chunk_retry(fd) if ready else None

    @property
    def pre_stdin_init_ms(self) -> float | None: return self._init_elapsed_ms

    def wait_for_pre_stdin_init(
        self, *, timeout_s: float = 5.0, marker: bytes = b'"event":"init"', max_bytes: int = 65536, cancel_fn: CancelFn | None = None,
    ) -> tuple[bool, float | None]:
        """Ограниченная защёлка init до записи в stdin (единый читатель stdout)."""
        if self._init_latched:
            return True, self._init_elapsed_ms
        started, cap, buf = time.monotonic(), max(1, max_bytes), bytearray(self._init_bytes)
        deadline = started + max(0.0, timeout_s)
        while not _check_cancel(cancel_fn) and (rem := deadline - time.monotonic()) > 0.0:
            if (data := self._read_step(min(_POLL_TICK_S, rem))) is None:
                continue
            if not data:
                break
            self._prefetched_chunks.append(data)
            if len(buf) + len(data) > cap:
                buf.extend(data[: max(0, cap - len(buf))])
                break
            buf.extend(data)
            if marker in buf or b'"init"' in buf or any(b"init" in ln for ln in buf.split(b"\n")[:-1]):
                self._init_bytes, self._init_latched, self._init_elapsed_ms = bytes(buf), True, max(0.0, (time.monotonic() - started) * 1000.0)
                return True, self._init_elapsed_ms
        self._init_bytes, self._init_elapsed_ms = bytes(buf), max(0.0, (time.monotonic() - started) * 1000.0)
        return False, self._init_elapsed_ms

    def iter_chunks(self, timeout_s: float, *, cancel_fn: CancelFn | None = None) -> Iterator[bytes]:
        window, deadline = max(0.01, timeout_s), time.monotonic() + max(0.01, timeout_s)
        while True:
            if _check_cancel(cancel_fn):
                raise InterruptedError("cancelled")
            if self._prefetched_chunks:
                deadline = time.monotonic() + window
                yield self._prefetched_chunks.pop(0)
                continue
            if (rem := deadline - time.monotonic()) <= 0.0:
                err = TimeoutError(f"worker idle timeout ({window}s)")
                setattr(err, "timeout_phase", "idle")
                raise err
            data = self._read_step(min(_POLL_TICK_S, rem))
            if data is None:
                continue
            if not data:
                return
            deadline = time.monotonic() + window
            yield data

    def _wait_quiet(self, timeout_s: float) -> None:
        try:
            self._proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            pass

    def terminate_group(self, timeout_s: float) -> bool:
        half = max(0.05, timeout_s / 2.0)
        if self.alive() or pgid_alive(self._pgid):
            _kill_pgid(self._pgid, signal.SIGTERM)
            self._wait_quiet(half)
        if self.alive() or pgid_alive(self._pgid):
            _kill_pgid(self._pgid, signal.SIGKILL)
            self._wait_quiet(max(0.05, timeout_s))
            deadline = time.monotonic() + half
            while pgid_alive(self._pgid) and time.monotonic() < deadline:
                time.sleep(0.01)
        dead = not self.alive() and not pgid_alive(self._pgid)
        self.close()
        return dead

    def close(self) -> None:
        with self._io_lock:
            self._closed = True
            for pipe in (self._proc.stdin, self._proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

class NdjsonLineBuffer:
    """Ограниченный буфер склейки произвольных байтовых чанков (UTF-8) в NDJSON."""

    def __init__(self, max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES) -> None:
        self._dec = codecs.getincrementaldecoder("utf-8")("replace")
        self._max_line_bytes = max(1024, max_line_bytes)
        self._buf = ""

    def _check_len(self, line: str) -> None:
        if len(line.encode("utf-8")) > self._max_line_bytes:
            raise ValueError("ndjson_line_too_large")

    def feed(self, chunk: bytes) -> list[str]:
        self._buf += self._dec.decode(chunk, final=False)
        if "\n" not in self._buf:
            self._check_len(self._buf)
            return []
        parts = self._buf.split("\n")
        self._buf = parts.pop()
        for line in parts:
            self._check_len(line.rstrip("\r"))
        self._check_len(self._buf)
        return [line.rstrip("\r") for line in parts]

    def flush(self) -> str:
        self._buf += self._dec.decode(b"", final=True)
        tail, self._buf = self._buf.rstrip("\r"), ""
        self._check_len(tail)
        return tail

def merge_usage(chunk: DecodedChunk, current: Usage) -> Usage:
    u = chunk.usage
    if u is None or u.scope is UsageScope.SESSION_COUNTER or u.input_tokens is None or u.output_tokens is None:
        return current
    return Usage(u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_creation_tokens)

def emit_chunk(sink: StreamSink | None, chunk: DecodedChunk, acc: StreamAcc) -> bool:
    for kind, text, store in (("reasoning", chunk.reasoning, acc.reasonings), ("content", chunk.text, acc.texts)):
        if text:
            store.append(text)
            if sink is not None:
                acc.emitted = True
                if not sink(kind, text):
                    return False
    return True

def is_cancelled(ctx: TurnContext) -> bool:
    fn: object = getattr(ctx.cancel_event, "is_set", None)
    return bool(fn()) if callable(fn) else False

def error_result(acc: StreamAcc, fallback_err: str) -> TurnResult:
    return TurnResult(state="error", rc=1, text="".join(acc.texts), reasoning="".join(acc.reasonings), usage=acc.usage, err=acc.err or fallback_err)
