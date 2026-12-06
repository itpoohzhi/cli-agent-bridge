"""L1 I/O store for the restart-free Codex `fast` live flag."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Final, cast

from core.state_paths import resolve_state_dir
from core.stdio_resident.codex_service_tier import (
    FAST_FLAG_PATH_ENV, FAST_KILLSWITCH_PATH_ENV, CodexFastStatus,
    LiveFastFlagState, is_fast_all_enabled, is_service_tier_enabled,
)

__all__ = [
    "FAST_FLAG_PATH_ENV", "CodexFastStatus", "LiveFastFlagState",
    "is_fast_killswitch_file_active", "read_codex_fast_status",
    "read_live_fast_flag", "read_raw_live_fast_flag",
    "resolve_fast_flag_path", "write_live_fast_flag",
]

_MAX_FLAG_FILE_BYTES: Final[int] = 4096
_FLAG_CACHE_LOCK = threading.Lock()
_FLAG_CACHE: dict[Path, tuple[tuple[int, int, int], LiveFastFlagState]] = {}


def _env_source(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _os_flag(name: str) -> int:
    val: object = getattr(os, name, 0)
    return val if isinstance(val, int) else 0


def _clear_cache(flag_path: Path) -> None:
    with _FLAG_CACHE_LOCK:
        _ = _FLAG_CACHE.pop(flag_path, None)


def resolve_fast_flag_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve live fast-flag JSON path from `BRIDGE_CODEX_FAST_FLAG_PATH` or `resolve_state_dir(env)`."""
    raw = str(_env_source(env).get(FAST_FLAG_PATH_ENV) or "").strip()
    return Path(os.path.expanduser(raw)) if raw else resolve_state_dir(env) / "codex-fast-flag.json"


def is_fast_killswitch_file_active(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the external kill-switch file path is configured and is a regular file (no symlinks)."""
    raw = str(_env_source(env).get(FAST_KILLSWITCH_PATH_ENV) or "").strip()
    if not raw:
        return False
    try:
        return stat.S_ISREG(os.lstat(os.path.abspath(os.path.expanduser(raw))).st_mode)
    except (OSError, ValueError):
        return False


def _fstat_regular(fd: int) -> tuple[int, int, int] | None:
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FLAG_FILE_BYTES:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _read_bounded_fd(fd: int, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    try:
        while total <= limit:
            chunk = os.read(fd, limit + 1 - total)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        return None
    return None


def _parse_flag_bytes(raw_bytes: bytes | None) -> LiveFastFlagState | None:
    if raw_bytes is None:
        return None
    try:
        raw_obj = cast("object", json.loads(raw_bytes.decode("utf-8")))
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(raw_obj, dict):
        return None
    raw = cast("dict[object, object]", raw_obj)
    return LiveFastFlagState(fast_all=raw.get("fast_all") is True, killswitch=raw.get("killswitch") is True)


def _read_cached_flag_file(flag_path: Path) -> LiveFastFlagState:
    flags = os.O_RDONLY | _os_flag("O_NOFOLLOW") | _os_flag("O_NONBLOCK") | _os_flag("O_CLOEXEC")
    try:
        fd = os.open(os.path.abspath(flag_path), flags)
    except (OSError, ValueError):
        _clear_cache(flag_path)
        return LiveFastFlagState()
    try:
        sig = _fstat_regular(fd)
        if sig is not None:
            with _FLAG_CACHE_LOCK:
                cached = _FLAG_CACHE.get(flag_path)
            if cached is not None and cached[0] == sig:
                return cached[1]
            state = _parse_flag_bytes(_read_bounded_fd(fd, _MAX_FLAG_FILE_BYTES))
            if state is not None:
                with _FLAG_CACHE_LOCK:
                    _FLAG_CACHE[flag_path] = (sig, state)
                return state
    finally:
        os.close(fd)
    _clear_cache(flag_path)
    return LiveFastFlagState()


def read_raw_live_fast_flag(env: Mapping[str, str] | None = None) -> LiveFastFlagState:
    """Read raw live fast-flag JSON without external kill-switch file masking."""
    return _read_cached_flag_file(resolve_fast_flag_path(env))


def read_live_fast_flag(env: Mapping[str, str] | None = None) -> LiveFastFlagState:
    """Read live fast-flag JSON with thread-safe `(st_ino, st_mtime_ns, st_size)` caching."""
    if is_fast_killswitch_file_active(env):
        return LiveFastFlagState(fast_all=False, killswitch=True)
    return _read_cached_flag_file(resolve_fast_flag_path(env))


def read_codex_fast_status(env: Mapping[str, str] | None = None) -> CodexFastStatus:
    """Return live fast-flag status snapshot evaluated against L0 policy."""
    state = read_live_fast_flag(env)
    return CodexFastStatus(
        fast_all=is_fast_all_enabled(env, flag_state=state), killswitch=state.killswitch,
        service_tier_enabled=is_service_tier_enabled(env, flag_state=state),
        flag_path=str(resolve_fast_flag_path(env)),
    )


def write_live_fast_flag(path: Path, state: LiveFastFlagState) -> LiveFastFlagState:
    """Atomically persist `LiveFastFlagState` via temp file + fsync + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"fast_all": state.fast_all, "killswitch": state.killswitch}, handle, indent=2, sort_keys=True)
            _ = handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    _clear_cache(path)
    return state
