"""Poll-slice read wrapper with child liveness checks and pre-header keepalive."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from core.stdio_resident.process_io import TIMEOUT
from core.stdio_resident.runtime_types import ResidentStreamError

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_DEFAULT_POLL_SLICE_S = 0.5
_MIN_POLL_SLICE_S = 0.05
_MAX_POLL_SLICE_S = 1.0


@runtime_checkable
class ChildHandle(Protocol):
    """Protocol for a child process handle exposing a liveness probe."""

    def is_alive(self) -> bool: ...


@runtime_checkable
class _PollableProc(Protocol):
    def poll(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class PollSliceOptions:
    """Configuration for bounded poll-slice reads and pre-header keepalive ticks."""

    keepalive: Callable[[], bool] | None = None
    keepalive_interval_s: float = 15.0
    now_fn: Callable[[], float] = time.monotonic
    last_ka_ref: list[float] | None = None
    environ: Mapping[str, str] | None = None


def _env_map(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _parse_bool_flag(environ: Mapping[str, str] | None, key: str, default: bool) -> bool:
    raw = _env_map(environ).get(key)
    if raw is None:
        return default
    norm = raw.strip().lower()
    if norm in _TRUE_VALUES:
        return True
    if norm in _FALSE_VALUES:
        return False
    return default


def pre_header_keepalive_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True if BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED is enabled (default False)."""
    return _parse_bool_flag(environ, "BRIDGE_PRE_HEADER_KEEPALIVE_ENABLED", False)


def keepalive_killswitch_active(environ: Mapping[str, str] | None = None) -> bool:
    """Return True if BRIDGE_KEEPALIVE_KILLSWITCH_PATH points to an existing file."""
    raw = _env_map(environ).get("BRIDGE_KEEPALIVE_KILLSWITCH_PATH", "").strip()
    if not raw:
        return False
    with suppress(OSError):
        return Path(raw).is_file()
    return False


def effective_pre_header_keepalive_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True when pre-header keepalive is enabled and killswitch file is absent."""
    return pre_header_keepalive_enabled(environ) and not keepalive_killswitch_active(environ)


def poll_slice_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True if BRIDGE_RESIDENT_POLL_SLICE_ENABLED is enabled (default True)."""
    return _parse_bool_flag(environ, "BRIDGE_RESIDENT_POLL_SLICE_ENABLED", True)


def resolve_poll_slice_s(environ: Mapping[str, str] | None = None) -> float:
    """Resolve BRIDGE_RESIDENT_POLL_SLICE_S clamped to [0.05, 1.0], defaulting to 0.5."""
    raw = _env_map(environ).get("BRIDGE_RESIDENT_POLL_SLICE_S")
    val = _DEFAULT_POLL_SLICE_S
    if raw is not None and raw.strip():
        with suppress(ValueError, TypeError):
            val = float(raw.strip())
    if not math.isfinite(val):
        val = _DEFAULT_POLL_SLICE_S
    return min(_MAX_POLL_SLICE_S, max(_MIN_POLL_SLICE_S, val))


def assert_child_alive(handle: object) -> None:
    """Raise ResidentStreamError if child exited, reaping zombie if proc.poll exists."""
    if isinstance(handle, ChildHandle) and not handle.is_alive():
        proc: object = getattr(handle, "proc", None)
        if isinstance(proc, _PollableProc):
            with suppress(Exception):
                _ = proc.poll()
        raise ResidentStreamError("resident child process exited", code="resident_process_exited")


def read_next_with_poll_slice(
    read_next_fn: Callable[[object, float], tuple[str, object]],
    handle: object,
    timeout_s: float,
    opts: PollSliceOptions | None = None,
) -> tuple[str, object]:
    """Read next tagged line in bounded poll slices, checking child liveness and ticking keepalive."""
    cfg = opts if opts is not None else PollSliceOptions()
    if not poll_slice_enabled(cfg.environ):
        return read_next_fn(handle, timeout_s)
    now = cfg.now_fn()
    deadline = now + max(0.01, timeout_s)
    ka_ref = cfg.last_ka_ref if cfg.last_ka_ref is not None else [now]
    if not ka_ref:
        ka_ref.append(now)
    while now < deadline:
        assert_child_alive(handle)
        step = min(resolve_poll_slice_s(cfg.environ), max(0.01, deadline - now))
        kind, tagged = read_next_fn(handle, step)
        if kind != TIMEOUT:
            return kind, tagged
        assert_child_alive(handle)
        now = cfg.now_fn()
        if cfg.keepalive is not None and now - ka_ref[0] >= cfg.keepalive_interval_s:
            _ = cfg.keepalive()
            ka_ref[0] = now
    return TIMEOUT, None
