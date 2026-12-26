"""Транспорт, NDJSON-буфер, eligibility и стриминг-хелперы для резидентного пула agy."""

from __future__ import annotations

import codecs
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
import errno
import os
import select
import signal
import subprocess
import time
from typing import Protocol

from adapters.stdio_drivers.agy_driver import AgyStreamJsonDriver
from core.agy_clean_home import is_zero_canon_turn
from core.agy_resident_home import (
    PoolPolicy, ResidentAffinityKey, extract_subagent_id, is_known_owner,
)
from core.backend_adapter import StreamSink, TurnContext, TurnResult
from core.backend_routing_models import Usage
from core.lossless_contracts import HARD_FRAME_CLAMP_BYTES
from core.resident_identity import ResidentRequestError
from core.stdio_resident.protocol_driver import DecodedChunk
from core.turn_usage import UsageScope

__all__ = (
    "EligibilityDecision", "NdjsonLineBuffer", "SubprocessWorkerTransport",
    "TransportFactory", "WorkerTransport", "classify_eligibility",
)

@dataclass(frozen=True, slots=True)
class EligibilityDecision:
    eligible: bool
    reason: str
    key: ResidentAffinityKey | None = None
    frame: bytes = b""

class WorkerTransport(Protocol):
    @property
    def pid(self) -> int: ...
    @property
    def pgid(self) -> int: ...
    def rss_mb(self) -> int: ...
    def alive(self) -> bool: ...
    def write_frame(self, frame: bytes) -> None: ...
    def iter_chunks(self, timeout_s: float) -> Iterator[bytes]: ...
    def terminate_group(self, timeout_s: float) -> None: ...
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
    """Возвращает True, если в процессной группе ещё есть живые процессы."""
    try:
        if pgid <= 0:
            return False
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True

def _read_rss_kb(pid: int) -> int:
    try:
        proc = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True, text=True, check=False, timeout=2.0,
        )
        out = proc.stdout.strip()
        return int(out) if out.isdigit() else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0

def _read_chunk_retry(fd: int) -> bytes | None:
    try:
        return os.read(fd, 65536)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
            return None
        raise

def _kill_pgid(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:
        pass

class SubprocessWorkerTransport:
    """Транспорт дочернего процесса в отдельной PGID со sliding idle-окном."""

    def __init__(self, argv: list[str], env: Mapping[str, str], cwd: str | None = None) -> None:
        self._proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(env), cwd=cwd or None, start_new_session=True, bufsize=0,
        )
        try:
            self._pgid = os.getpgid(self._proc.pid)
        except OSError:
            self._pgid = self._proc.pid

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def pgid(self) -> int:
        return self._pgid

    def alive(self) -> bool:
        return self._proc.poll() is None

    def rss_mb(self) -> int:
        return 0 if not self.alive() else _read_rss_kb(self._proc.pid) // 1024

    def write_frame(self, frame: bytes) -> None:
        if self._proc.stdin is None:
            raise BrokenPipeError("worker stdin closed")
        self._proc.stdin.write(frame)
        self._proc.stdin.flush()

    def iter_chunks(self, timeout_s: float) -> Iterator[bytes]:
        if self._proc.stdout is None:
            return
        fd, window = self._proc.stdout.fileno(), max(0.01, timeout_s)
        deadline = time.monotonic() + window
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0 or not select.select([fd], [], [], rem)[0]:
                raise TimeoutError(f"worker idle timeout ({window}s)")
            data = _read_chunk_retry(fd)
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

    def terminate_group(self, timeout_s: float) -> None:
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
        self.close()

    def close(self) -> None:
        for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

class NdjsonLineBuffer:
    """Склейка произвольных байтовых чанков (включая разорванный UTF-8) в NDJSON."""

    def __init__(self) -> None:
        self._dec = codecs.getincrementaldecoder("utf-8")("replace")
        self._buf = ""

    def feed(self, chunk: bytes) -> list[str]:
        self._buf += self._dec.decode(chunk, final=False)
        if "\n" not in self._buf:
            return []
        parts = self._buf.split("\n")
        self._buf = parts.pop()
        return [line.rstrip("\r") for line in parts]

    def flush(self) -> str:
        self._buf += self._dec.decode(b"", final=True)
        tail, self._buf = self._buf.rstrip("\r"), ""
        return tail

def _encode_checked(prompt: str, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> bytes | str:
    try:
        frame = driver.encode_turn(prompt)
    except ResidentRequestError as exc:
        return "frame_oversize" if exc.http_status == 413 else "encode_error"
    limit = min(policy.frame_clamp_bytes, HARD_FRAME_CLAMP_BYTES)
    return "frame_oversize" if len(frame) > limit else frame

def classify_eligibility(ctx: TurnContext, driver: AgyStreamJsonDriver, policy: PoolPolicy) -> EligibilityDecision:
    """Fail-closed допуск хода в резидентный пул до любого side effect."""
    checks = (
        (is_zero_canon_turn(ctx), "zero_canon"),
        (bool(ctx.conversation_id), "external_conversation_id"),
        (not ctx.conversation_ephemeral, "non_ephemeral_conversation"),
        (bool(ctx.images), "images_unsupported_in_pool"),
        (not is_known_owner(ctx.owner_hash), "unknown_owner"),
    )
    if reason := next((r for bad, r in checks if bad), ""):
        return EligibilityDecision(False, reason)
    if not (sub_id := extract_subagent_id(ctx)):
        return EligibilityDecision(False, "missing_subagent_id")
    encoded = _encode_checked(ctx.prompt, driver, policy)
    if isinstance(encoded, str):
        return EligibilityDecision(False, encoded)
    key = ResidentAffinityKey(ctx.owner_hash, sub_id, ctx.target_model or ctx.model, ctx.effort, "standard")
    return EligibilityDecision(True, "ok", key, encoded)

def merge_usage(chunk: DecodedChunk, current: Usage) -> Usage:
    """Не экспортирует cumulative SESSION_COUNTER как снимок одного хода."""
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
    return TurnResult(
        state="error", rc=1, text="".join(acc.texts),
        reasoning="".join(acc.reasonings), usage=acc.usage, err=acc.err or fallback_err,
    )
