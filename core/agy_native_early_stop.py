"""Fail-closed policy and predicates for AGY native-tool early stop."""

from __future__ import annotations

import json
import math
import os
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final, cast

from core.agy_flag_config import (
    AgyConfigOrigin,
    resolve_agy_bool_flag,
    select_agy_config_path,
)

AGY_NATIVE_TOOL_EARLY_STOP_FLAG: Final[str] = "AGY_NATIVE_TOOL_EARLY_STOP_ENABLED"
NATIVE_TOOL_EARLY_STOP_ERR: Final[str] = "native_tool_early_stop"
DEFAULT_EARLY_STOP_MAX_ATTEMPTS: Final[int] = 2
DEFAULT_RETIRED_EPOCH_CAPACITY: Final[int] = 4096
DEFAULT_RETIRED_EPOCH_TTL_S: Final[float] = 600.0
_MAX_CONFIG_BYTES: Final[int] = 1_048_576
_READ_CHUNK_BYTES: Final[int] = 65_536


def _read_config_snapshot(path: str | Path) -> dict[str, object]:
    """Read a bounded regular JSON object file.

    O_NOFOLLOW protects the final config file component (parent directories must be trusted).
    """
    no_follow: int = getattr(os, "O_NOFOLLOW", 0)
    non_block: int = getattr(os, "O_NONBLOCK", 0)
    if not no_follow or not non_block:
        raise OSError("safe config open flags are unavailable")
    close_on_exec: int = getattr(os, "O_CLOEXEC", 0)
    flags = os.O_RDONLY | no_follow | non_block | close_on_exec
    fd = os.open(os.path.expanduser(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("config path is not a regular file")
        if st.st_size > _MAX_CONFIG_BYTES:
            raise ValueError("config file exceeds maximum byte limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, _READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_CONFIG_BYTES:
                raise ValueError("config file exceeds maximum byte limit")
            chunks.append(chunk)
    finally:
        os.close(fd)
    parsed: object = json.loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("config root must be a JSON object")
    raw_obj = cast(dict[object, object], parsed)
    snapshot: dict[str, object] = {}
    for key, value in raw_obj.items():
        if not isinstance(key, str):
            raise ValueError("config keys must be strings")
        snapshot[key] = value
    return snapshot


def load_native_tool_early_stop_enabled(
    default_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Resolve the native-tool early-stop flag fail-closed from env and config."""
    try:
        environ: Mapping[str, str] = os.environ if env is None else env
        selected, source = select_agy_config_path(
            environ,
            default_path=default_path,
            allow_legacy_hub=False,
        )
        origin = AgyConfigOrigin(selected_path=selected, path_source=source)
        if selected is None:
            return resolve_agy_bool_flag(
                AGY_NATIVE_TOOL_EARLY_STOP_FLAG,
                default=False,
                env=environ,
                snapshot=None,
                origin=origin,
            ).value
        try:
            snapshot = _read_config_snapshot(selected)
        except FileNotFoundError:
            return resolve_agy_bool_flag(
                AGY_NATIVE_TOOL_EARLY_STOP_FLAG,
                default=False,
                env=environ,
                snapshot=None,
                origin=origin,
            ).value
        return resolve_agy_bool_flag(
            AGY_NATIVE_TOOL_EARLY_STOP_FLAG,
            default=False,
            env=environ,
            snapshot=snapshot,
            origin=origin,
        ).value
    except Exception:
        return False


def should_early_stop_native_tool(
    *,
    emulate_tools: bool,
    has_attachments: bool,
    zero_canon: bool,
    tool_calls: Sequence[object] | None,
    enabled: bool,
    is_terminal: bool = False,
) -> bool:
    """Return True iff native tool execution should stop early on this turn."""
    return (
        enabled is True
        and emulate_tools is True
        and not has_attachments
        and not zero_canon
        and not is_terminal
        and bool(tool_calls)
    )


def ctx_has_attachments(ctx: object) -> bool:
    """Return True if a turn context carries images, documents, or attachments."""
    return bool(
        getattr(ctx, "has_attachments", False)
        or getattr(ctx, "images", None)
        or getattr(ctx, "attachments", None)
        or getattr(ctx, "attachment_set", None)
        or getattr(ctx, "documents", None)
    )


def ctx_is_zero_canon(ctx: object) -> bool:
    """Return True when the turn context requests Zero-Canon isolation."""
    if getattr(ctx, "zero_canon", False):
        return True
    from core.agy_clean_home import is_zero_canon_turn

    return is_zero_canon_turn(ctx)


class EpochEarlyStopLatch:
    """Thread-safe per-epoch terminal latch with bounded LRU+TTL retired index."""

    def __init__(
        self,
        max_attempts: int = DEFAULT_EARLY_STOP_MAX_ATTEMPTS,
        retired_capacity: int = DEFAULT_RETIRED_EPOCH_CAPACITY,
        retired_ttl_s: float = DEFAULT_RETIRED_EPOCH_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if isinstance(retired_capacity, bool) or retired_capacity < 0:
            raise ValueError("retired_capacity must be >= 0")
        if isinstance(retired_ttl_s, bool) or retired_ttl_s < 0.0 or math.isnan(retired_ttl_s):
            raise ValueError("retired_ttl_s must be >= 0")
        self._max_attempts = max_attempts
        self._retired_capacity = retired_capacity
        self._retired_ttl_s = retired_ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._retired: OrderedDict[str, float] = OrderedDict()
        self._earliest_retired_at: float | None = None

    def _is_expired(self, now: float, retired_at: float) -> bool:
        return (now - retired_at) >= self._retired_ttl_s

    def _prune_expired_locked(self, now: float) -> None:
        if not self._retired:
            self._earliest_retired_at = None
            return
        if self._earliest_retired_at is not None and not self._is_expired(
            now, self._earliest_retired_at
        ):
            return
        expired = [k for k, ts in self._retired.items() if self._is_expired(now, ts)]
        for key in expired:
            del self._retired[key]
        self._earliest_retired_at = min(self._retired.values(), default=None)

    def _check_retired_locked(self, epoch_key: str, now: float) -> bool:
        retired_at = self._retired.get(epoch_key)
        if retired_at is None:
            return False
        if self._is_expired(now, retired_at):
            del self._retired[epoch_key]
            return False
        self._retired.move_to_end(epoch_key)
        return True

    def record_early_stop(self, epoch_key: str) -> bool:
        """Increment early-stop counter; return True once terminal latch triggers."""
        with self._lock:
            if self._check_retired_locked(epoch_key, self._clock()):
                return True
            count = self._active.get(epoch_key, 0) + 1
            self._active[epoch_key] = count
            return count >= self._max_attempts

    def is_latched(self, epoch_key: str) -> bool:
        """Return True if epoch_key is terminally latched (active or unexpired retired)."""
        with self._lock:
            if self._active.get(epoch_key, 0) >= self._max_attempts:
                return True
            return self._check_retired_locked(epoch_key, self._clock())

    def retire_epoch(self, epoch_key: str) -> None:
        """Move epoch_key from active tracking into the bounded retired index."""
        with self._lock:
            self._active.pop(epoch_key, None)
            now = self._clock()
            self._prune_expired_locked(now)
            if self._retired_capacity == 0 or self._retired_ttl_s == 0.0:
                self._retired.pop(epoch_key, None)
                return
            self._retired[epoch_key] = now
            self._retired.move_to_end(epoch_key)
            if self._earliest_retired_at is None or now < self._earliest_retired_at:
                self._earliest_retired_at = now
            while len(self._retired) > self._retired_capacity:
                self._retired.popitem(last=False)

    def active_count(self) -> int:
        """Return the number of currently active tracked epochs."""
        with self._lock:
            return len(self._active)

    def retired_count(self) -> int:
        """Return the number of unexpired retired epochs in the bounded index."""
        with self._lock:
            self._prune_expired_locked(self._clock())
            return len(self._retired)


__all__ = (
    "AGY_NATIVE_TOOL_EARLY_STOP_FLAG",
    "DEFAULT_EARLY_STOP_MAX_ATTEMPTS",
    "DEFAULT_RETIRED_EPOCH_CAPACITY",
    "DEFAULT_RETIRED_EPOCH_TTL_S",
    "EpochEarlyStopLatch",
    "NATIVE_TOOL_EARLY_STOP_ERR",
    "ctx_has_attachments",
    "ctx_is_zero_canon",
    "load_native_tool_early_stop_enabled",
    "should_early_stop_native_tool",
)
