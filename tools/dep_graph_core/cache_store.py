"""Блокировка, чтение и атомарная публикация записей файлового кэша."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol, TypedDict, cast

from .graph import DependencyGraph
from .io_safe import SourceSnapshot, is_private, open_cache_directory, posix_open_flags
from .models import GraphHooks, GraphPayload, ScanFailure

__all__ = ["CacheLimits", "_Inputs", "_json_bytes", "_load", "_locked_directory", "_store"]

_ENTRY_NAME = re.compile(r"[0-9a-f]{64}\.json")


class _FileLocking(Protocol):
    @property
    def LOCK_EX(self) -> int: ...

    def flock(self, fd: int, operation: int, /) -> None: ...


@dataclass(frozen=True)
class CacheLimits:
    """Размер, количество и срок хранения записей локального кэша."""

    max_entries: int = 16
    max_entry_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 64 * 1024 * 1024
    ttl_s: float = 7 * 86400.0


@dataclass(frozen=True)
class _Inputs:
    repo: Path
    tracked: Sequence[str]
    snapshot: SourceSnapshot
    key: str


class _PayloadJSON(TypedDict):
    files: list[str]
    deps: dict[str, dict[str, list[str]]]
    edge_kinds: list[tuple[str, str, list[str]]]
    stats: dict[str, int]
    unresolved_dyn: list[tuple[str, int, str]]
    scan_failures: list[dict[str, str]]
    build_s: float


def _json_bytes(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


@contextmanager
def _locked_directory(path: Path, locking: _FileLocking | None) -> Generator[int]:
    if locking is None:
        raise OSError("locking_unavailable")
    with open_cache_directory(path) as directory:
        if not is_private(os.fstat(directory)):
            raise PermissionError("cache directory must be private")
        locking.flock(directory, locking.LOCK_EX)
        yield directory


def _encode(key: str, graph: DependencyGraph) -> bytes:
    payload = GraphPayload(
        graph.files,
        {layer: {src: sorted(dst) for src, dst in edges.items()} for layer, edges in graph.deps.items()},
        [(src, dst, sorted(kinds)) for (src, dst), kinds in sorted(graph.edge_kinds.items())],
        dict(graph.stats),
        graph.unresolved_dyn,
        graph.scan_failures,
        graph.build_s,
    )
    raw = _json_bytes(asdict(payload))
    return _json_bytes({"key": key, "payload_sha256": sha256(raw).hexdigest(), "payload": raw.decode("ascii")})


def _decode(raw: bytes, inputs: _Inputs, hooks: GraphHooks) -> DependencyGraph:
    envelope = cast("dict[str, object]", json.loads(raw))
    payload = envelope["payload"]
    if not isinstance(payload, str) or envelope["key"] != inputs.key:
        raise ValueError("invalid cache envelope")
    if sha256(payload.encode("ascii")).hexdigest() != envelope["payload_sha256"]:
        raise ValueError("invalid payload checksum")
    data = cast("_PayloadJSON", json.loads(payload))
    if data["files"] != [rel for rel in inputs.tracked if rel in inputs.snapshot.sources]:
        raise ValueError("cached file list differs from inputs")
    state = GraphPayload(
        data["files"],
        data["deps"],
        data["edge_kinds"],
        data["stats"],
        [(rel, line, name) for rel, line, name in data["unresolved_dyn"]],
        [ScanFailure(**failure) for failure in data["scan_failures"]],
        data["build_s"],
    )
    return DependencyGraph.from_payload(inputs.repo, inputs.tracked, state, hooks)


def _load(directory: int, inputs: _Inputs, limits: CacheLimits, hooks: GraphHooks) -> DependencyGraph:
    flags = os.O_RDONLY | posix_open_flags("O_NOFOLLOW", "O_NONBLOCK")
    descriptor = os.open(f"{inputs.key}.json", flags, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not is_private(info):
            raise PermissionError("cache entry must be a private regular file")
        if not 0 < info.st_size <= limits.max_entry_bytes:
            raise ValueError("invalid cache entry size")
        if not 0 <= time.time() - info.st_mtime < limits.ttl_s:
            raise ValueError("cache entry expired")
        raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise ValueError("cache entry changed during read")
        graph = _decode(raw, inputs, hooks)
        os.utime(descriptor, None)
        return graph


def _publish(directory: int, name: str, raw: bytes) -> None:
    temporary = f".dep-graph-{secrets.token_hex(16)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | posix_open_flags("O_NOFOLLOW")
    descriptor = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            _ = stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def _entries(directory: int, replacement: str) -> tuple[list[tuple[int, str, int]], int]:
    entries: list[tuple[int, str, int]] = []
    total = 0
    for name in os.listdir(directory):
        if name == replacement:
            continue
        with suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            total += info.st_size
            if is_private(info) and _ENTRY_NAME.fullmatch(name):
                entries.append((info.st_mtime_ns, name, info.st_size))
    return sorted(entries), total


def _reserve(directory: int, name: str, size: int, limits: CacheLimits) -> bool:
    entries, total = _entries(directory, name)
    occupied = total - sum(entry_size for _, _, entry_size in entries)
    if occupied + size > limits.max_total_bytes or limits.max_entries < 1:
        return False
    count = len(entries) + 1
    now = time.time_ns()
    for mtime, entry, entry_size in entries:
        age_s = (now - mtime) / 1_000_000_000
        if age_s <= limits.ttl_s and total + size <= limits.max_total_bytes and count <= limits.max_entries:
            break
        with suppress(FileNotFoundError):
            os.unlink(entry, dir_fd=directory)
        count -= 1
        total -= entry_size
    return True


def _store(directory: int, key: str, graph: DependencyGraph, limits: CacheLimits) -> str:
    raw = _encode(key, graph)
    if len(raw) > limits.max_entry_bytes:
        return "entry too large"
    name = f"{key}.json"
    try:
        if not _reserve(directory, name, len(raw), limits):
            return "cache quota exceeded"
        _publish(directory, name, raw)
    except OSError as exc:
        return f"cache write error ({type(exc).__name__})"
    return ""
