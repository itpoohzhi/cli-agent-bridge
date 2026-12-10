"""Explicit SQ isolation fixtures; import the fixtures into each SQ test module."""

from __future__ import annotations

import builtins
import fcntl
import io
import json
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import pytest

SHARED_CACHE = Path("/tmp/cli-agent-bridge-429-cache.json")


@dataclass
class FakeClock:
    """One controllable wall/monotonic domain, without sleeping."""

    now_s: float = 1_750_000_000.0

    def __call__(self) -> float:
        return self.now_s

    def advance(self, seconds: float) -> float:
        self.now_s += seconds
        return self.now_s


@dataclass(frozen=True)
class SqPaths:
    quota_cache: Path
    checkpoint: Path
    dynamic_config: Path


class Stoppable(Protocol):
    def stop(self) -> None: ...


def stop_runtimes(runtimes: list[Stoppable]) -> None:
    """Attempt every teardown even if one runtime fails to stop."""
    errors: list[Exception] = []
    for runtime in reversed(runtimes):
        try:
            runtime.stop()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise ExceptionGroup("SQ runtime teardown failed", errors)


def guard_shared_cache(
    monkeypatch: pytest.MonkeyPatch,
    protected_path: Path = SHARED_CACHE,
) -> None:
    """Block writes before they happen, including symlinks and dir-fd operations.

    This is an in-process guard. Child tests must install it themselves and
    inherit the isolated paths; it is not an OS sandbox for arbitrary children.
    """
    protected = protected_path.resolve()
    original_open, original_io_open = builtins.open, io.open
    original_os_open = os.open
    original_rename, original_replace, original_link = os.rename, os.replace, os.link

    def fd_path(fd: int) -> Path:
        if sys.platform == "darwin":
            # Darwin F_GETPATH; /dev/fd entries are not resolvable symlinks.
            raw = fcntl.fcntl(fd, 50, bytes(1024))
            return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        return (Path("/proc/self/fd") / str(fd)).resolve(strict=True)

    def check(path: Any, dir_fd: int | None = None) -> None:
        candidate = fd_path(path) if isinstance(path, int) else Path(os.fsdecode(path))
        if not candidate.is_absolute() and dir_fd is not None:
            candidate = fd_path(dir_fd) / candidate
        if candidate.resolve() in (protected, protected_path.absolute()):
            raise AssertionError("SQ shared-cache write forbidden")
        if candidate.exists() and protected.exists() and candidate.samefile(protected):
            raise AssertionError("SQ shared-cache write forbidden")

    def file_open(original: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if any(flag in mode for flag in "wax+"):
                check(file)
            return original(file, mode, *args, **kwargs)

        return guarded

    def os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            check(path, kwargs.get("dir_fd"))
        return original_os_open(path, flags, *args, **kwargs)

    def publication(original: Callable[..., Any]) -> Callable[..., Any]:
        def guarded(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            check(src, kwargs.get("src_dir_fd"))
            check(dst, kwargs.get("dst_dir_fd"))
            return original(src, dst, *args, **kwargs)

        return guarded

    monkeypatch.setattr(builtins, "open", file_open(original_open))
    monkeypatch.setattr(io, "open", file_open(original_io_open))
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(os, "rename", publication(original_rename))
    monkeypatch.setattr(os, "replace", publication(original_replace))
    monkeypatch.setattr(os, "link", publication(original_link))


@pytest.fixture
def sq_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SqPaths:
    """Clear both SQ namespaces and bind every persistence path before runtime use."""
    guard_shared_cache(monkeypatch)
    for key in tuple(os.environ):
        if key.startswith(("BRIDGE_SLIDING_QUARANTINE_", "BRIDGE_SQ_")):
            monkeypatch.delenv(key)
    paths = SqPaths(
        tmp_path / "quota.json", tmp_path / "checkpoint.json", tmp_path / "dynamic.json"
    )
    monkeypatch.setenv("BRIDGE_QUOTA_CACHE_PATH", str(paths.quota_cache))
    monkeypatch.setenv("BRIDGE_SQ_CHECKPOINT_PATH", str(paths.checkpoint))
    monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(paths.dynamic_config))
    return paths


@pytest.fixture
def sq_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sq_runtimes(sq_isolation: SqPaths) -> Iterator[list[Stoppable]]:
    """Register a runtime immediately after construction, before calling start()."""
    del sq_isolation
    runtimes: list[Stoppable] = []
    try:
        yield runtimes
    finally:
        stop_runtimes(runtimes)


@pytest.fixture
def sq_publish_config(
    sq_isolation: SqPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[object], Path]:
    """Publish a fresh path to exercise real config reads without global TTL sleeps."""
    generation = 0

    def publish(data: object) -> Path:
        nonlocal generation
        generation += 1
        path = sq_isolation.dynamic_config.with_name(f"dynamic-{generation}.json")
        path.write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setenv("BRIDGE_DYNAMIC_CONFIG_PATH", str(path))
        return path

    return publish
